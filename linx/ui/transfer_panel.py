"""文件传输面板。

同一个控件服务两个位置，靠构造参数切换形态：

  * **主窗口**（默认）：完整表格，方向上区分收发，带速率、进度、用时，
    右键可取消 / 重发 / 打开文件。
  * **聊天窗右侧**（``compact=True``）：原版飞秋把文件区放在聊天窗右边，
    上下两块 ——「要接收的文件」和「发送文件监视」。这里用同一个控件开两份，
    分别用 ``direction=IN`` / ``direction=OUT`` + ``peer_ip`` 过滤。

紧凑形态的两块**语义完全不同**，所以按钮也完全分开（对齐原版）：

  ==============  ========================================================
  面板            行内容 / 按钮
  ==============  ========================================================
  要接收的文件    待决策的「邀约」(:class:`PendingOffer`) + 正在下载的任务；
                  两行按钮「全部接收 / 接收」「全部另存 / 全部拒收 / 另存 /
                  取消」，表格两列「名称 / 类型」（§2.63 逐像素对齐原版）
  发送文件        标题行 = **无框**「发送文件」文字 + 四颗格状小按钮「监视 /
                  目录 / 文件 / 取消」（§2.62：同一行 166px 排满；「监视」按下
                  打开独立的「文件传送监视」窗，§2.29）；表格四列
  ==============  ========================================================

"拖进来的文件先进队列、点「发送(S)」才真发"是原版行为，队列就落在
「发送文件监视」里 —— 这也是本控件为什么要认识"还没成为任务的路径"。

完整形态（主窗口）在原有基础上补了：

  * 方向上区分收发（⬆ 发送 / ⬇ 接收）
  * 实时速率（由已传字节 / 已用时间推算）
  * 取消 / 重发 / 打开文件 / 打开所在文件夹
  * 断点续传入口（失败的接收任务保留 ``.part``，可重试）
  * 未完成任务在重启后可被识别（``transfers`` 表里有 pending/active 记录）
"""

from __future__ import annotations

import os
from typing import Optional, Sequence

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QIcon
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QPushButton,

    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..model.message import Direction, PendingOffer, TransferState, TransferTask
from ..net.transfer import LIMIT_RANGE
from .icons import icon as make_icon
from .theme import Palette, _shade
from .widgets import elapsed_label, make_number_spin, reveal_in_file_manager
from ..i18n import tr, TrTable

#: 「限速值」的提示文字 —— **照抄原版**（``feiq_intel/strings_utf16.txt`` 8821 行）。
#:
#: 必须留着：光看"限速值"三个字，没人猜得出它是"越大越快"还是"越大越慢"，
#: 更猜不出它是延迟参数而不是字节速率。
_LIMIT_TIP = "发送文件网速限制(0-10000,0不限制,值越大速度越小)"

_STATE_LABELS = TrTable({
    TransferState.PENDING: tr("排队中"),
    TransferState.ACTIVE: tr("传输中"),
    TransferState.PAUSED: tr("已暂停"),
    TransferState.DONE: tr("已完成"),
    TransferState.FAILED: tr("失败"),
    TransferState.CANCELLED: tr("已取消"),
})

COLUMNS = TrTable([tr("方向"), tr("对端"), tr("文件名"), tr("大小"), tr("进度"), tr("速率"), tr("剩余"), tr("状态"), tr("用时")])
#: 原版「发送文件监视」是**四列网格表**：``名称 / 类型 / 大小 / 路径``（§2.26 ⑧）。
SEND_COLUMNS = TrTable([tr("名称"), tr("类型"), tr("大小"), tr("路径")])
#: 原版「要接收的文件」是**五列**（§2.64 用户实测：横向拖动滚动条能看到
#: 后面三列）：``名称 / 类型 / 大小 / 路径 / 时间``。可见区只有 165px，
#: 正好放下「名称 + 类型」，后三列靠**水平滚动条**看 —— 原版那条
#: 青绿色 ◀▶ 滚动条就是干这个的。
RECV_COLUMNS = TrTable([tr("名称"), tr("类型"), tr("大小"), tr("路径"), tr("时间")])
#: 五列的像素宽。可见区 166px 正好是「名称 115 + 类型 45 + 6px 的大小列」——
#: 这不是估的：原版截图里 名称/类型 的竖向网格线在 **x=461**（栏左 346 起，
#: 115 + 1px 边框 = 461），类型列右边界在 x=505（再往右就只剩大小列的头 6px）。
RECV_COLUMN_WIDTHS = (115, 45, 80, 240, 108)

#: 原版表格里文件名的颜色 —— 纯蓝（§2.63 采样 ``(0,1,253)``）。
RECV_LINK_COLOR = "#0000FF"
#: 原版接收区按钮高度（§2.63 实测：y79..98 / y99..118，各 20px）。
RECV_BUTTON_H = 20

#: 行类型（:attr:`TransferPanel._row_items` 里的 kind）
_ROW_OFFER = "offer"      # 待决策的文件邀约（一行 = 一个文件）
_ROW_PENDING = "pending"  # 待发送队列里的本地路径
_ROW_TASK = "task"        # 已在进行 / 已结束的传输任务

#: 接收面板的一行：``(PendingOffer, Attachment)``。
#:
#: 原版「要接收的文件」是**一个文件一行**，而"收 / 拒"的决定是按文件下的，
#: 所以行数据必须同时带上"哪一条邀约"和"哪一个附件"。
OfferItem = tuple

#: 两种"还没真正开始"的行在「状态」列显示什么
_OFFER_STATUS = "等待接收"
_PENDING_STATUS = "待发送"


def _human_size(size: int) -> str:
    if size <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    value = float(size)
    idx = 0
    while value >= 1024 and idx < len(units) - 1:
        value /= 1024
        idx += 1
    return f"{int(value)} {units[idx]}" if idx == 0 else f"{value:.1f} {units[idx]}"


class TransferPanel(QWidget):
    """传输列表。

    :param title:      顶部标题条文字；空串则不显示标题条
    :param peer_ip:    只显示该对端的任务（``None`` = 全部）
    :param direction:  只显示该方向的任务（``None`` = 双向）
    :param compact:    紧凑形态（聊天窗右侧用）

    ---- 紧凑接收形态（``direction=IN``）发出的信号 ----
    :attr:`acceptRequested` / :attr:`saveAsRequested` / :attr:`rejectRequested`

    ---- 紧凑发送形态（``direction=OUT``）发出的信号 ----
    :attr:`addFilesRequested` / :attr:`addFolderRequested` /
    :attr:`removePendingRequested` / :attr:`clearPendingRequested`
    携带的是 ``list[str]``（本地路径）。

    接收侧三个信号携带的是 **``list[OfferItem]``** —— ``OfferItem`` 就是
    ``(PendingOffer, Attachment)`` 二元组。原版「要接收的文件」是**一个文件一行**
    （所以一份邀约里 3 个文件就是 3 行，可以只收其中两个），
    而"收 / 拒"这个决定是**按文件**下的，所以信号里必须带上"哪一条邀约的哪一个附件"。
    """

    acceptRequested = Signal(list)        # list[OfferItem]
    saveAsRequested = Signal(list)        # list[OfferItem]
    rejectRequested = Signal(list)        # list[OfferItem]

    addFilesRequested = Signal()
    addFolderRequested = Signal()
    removePendingRequested = Signal(list)  # list[str]
    clearPendingRequested = Signal()

    #: 「监视」按钮按下（§2.29）：打开独立的「文件传送监视」窗。
    #: 原版帮助原文："可以选择发送文件栏旁边的文件监视按钮进行查看"。
    monitorRequested = Signal()

    #: 「应用限速值」按下（完整形态才有这个控件）。参数是 0~10000 的限速参数。
    speedLimitApplied = Signal(int)

    def __init__(
        self,
        app,
        *,
        palette: Palette,
        parent: Optional[QWidget] = None,
        title: str = "",
        peer_ip: Optional[str] = None,
        direction: Optional[Direction] = None,
        compact: bool = False,
    ):
        super().__init__(parent)
        self.app = app
        self.palette = palette
        self.peer_ip = peer_ip
        self.direction = direction
        self.compact = compact
        if compact and direction == Direction.OUT:
            # 原版「发送文件监视」是四列表（§2.26 ⑧），与接收侧的二列不同
            self.columns = SEND_COLUMNS
        elif compact:
            self.columns = RECV_COLUMNS
        else:
            self.columns = COLUMNS

        #: 已开始 / 已结束的传输任务（``task.uid`` -> 行号）
        self._rows: dict[str, int] = {}
        #: 当前表格每一行对应的条目，``refresh()`` 时重建
        self._row_items: list[tuple[str, object]] = []
        #: 待决策的文件邀约（只有紧凑接收面板会用到）
        self.offers: list[PendingOffer] = []
        #: 待发送队列里的本地路径（只有紧凑发送面板会用到）
        self.pending: list[str] = []
        #: 本面板建出来的按钮（换肤/测试回查用）
        self._buttons: list[QPushButton] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(4 if compact else 8, 4 if compact else 8,
                                4 if compact else 8, 4 if compact else 8)
        root.setSpacing(4 if compact else 6)
        if compact:
            # ★ 两块的边距都必须归零：
            #   · §2.62 发送区：标题「发送文件」和「监视 / 目录 / 文件 / 取消」
            #     四颗按钮**全在 y365..385 这一行**，正好排满 166px；
            #   · §2.63 接收区：按钮的第一颗从 x346 起、最后一颗到 x511 止，
            #     也就是**贴着右栏两边**排满，没有任何内边距。
            root.setContentsMargins(0, 0, 0, 0)
            root.setSpacing(0)

        self.title_label: Optional[QLabel] = None
        if title:
            self.title_label = QLabel(title)
            self.title_label.setObjectName("panelTitle")
            if compact and direction == Direction.OUT:
                # ★ §2.66 原版最大化逐像素复核（5x 放大）：这一行的框只圈住了
                #   **四颗按钮**（监视 / 目录 / 文件 / 取消），前面的「发送文件」
                #   是**无框纯文字**，字号与按钮一致、**不加粗**。
                #   1.5.5 给它 setBold(True) ⇒ 标题比右边按钮"大一圈"。
                #   ★ 字体用 setFont 锁宋体 9pt（§2.26 ⑧：QSS 会挑宽字体截字）；
                #   颜色/边框交给 _style_title()，两边必须是同一套值 —— 构造期的
                #   内联 setStyleSheet 优先级高于之后设的 QSS，写成两套会打架。
                self.title_label.setFont(
                    self._title_font(palette) if getattr(palette, "is_apple", False)
                    else QFont("SimSun", 9)
                )
                self._style_title()
                self.title_label.setFixedHeight(20)
            elif compact and direction == Direction.IN:
                # ★ §2.63 原版：「要接收的文件」是**蓝色粗体**，而且和
                #   「全部接收」「接收」**排在同一行**（y79..98），没有单独的
                #   标题条。1.5.2 把它做成一条淡紫底色块独占一行 —— 用户嫌丑。
                #   这里只做样式，**不加进布局**：由 _build_receive_buttons()
                #   拼到第一行最左边。
                self.title_label.setObjectName("recvPanelTitle")
                if getattr(palette, "is_apple", False):
                    _t = self._title_font(palette)
                else:
                    _t = QFont("SimSun", 9)
                    _t.setBold(True)
                self.title_label.setFont(_t)
                _recv_fg = (
                    palette.primary if getattr(palette, "is_apple", False)
                    else RECV_LINK_COLOR
                )
                self.title_label.setStyleSheet(
                    f"color:{_recv_fg};border:none;background:transparent;"
                    "padding:0;"
                )
                self.title_label.setFixedHeight(RECV_BUTTON_H)
                self.title_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            else:
                self._style_title()
            if compact and direction == Direction.OUT:
                # §2.62（用户点名纠正）：「发送文件」是 label，后面**紧跟着**
                # 四颗格状小按钮「监视」「目录」「文件」「取消」——**同一行**。
                # 原版 y365..385，166px 里排满；「监视」另开一行是 1.5.1 的错。
                row = QHBoxLayout()
                row.setContentsMargins(0, 0, 0, 0)
                row.setSpacing(0)
                # 标题吃**剩余宽度**（左对齐）—— 放 stretch 的话按钮一宽就截字。
                row.addWidget(self.title_label, 1)
                row.addWidget(self._small_bordered_button(
                    tr("监视"), tr("查看文件发送状态（打开「文件传送监视」窗）"),
                    self.monitorRequested.emit,
                ))
                for text, href, tip in (
                    (tr("目录"), "#folder", tr("把文件夹加入待发送队列")),
                    (tr("文件"), "#file", tr("把文件加入待发送队列")),
                    (tr("取消"), "#cancel", tr("移除选中的待发项 / 取消选中的传输")),
                ):
                    row.addWidget(self._small_bordered_button(
                        text, tip,
                        lambda h=href: self._title_link_activated(h),
                    ))
                # 原版「取消」右边缘到窗口右边还留 6~7px 空白，别贴死
                row.addSpacing(6)
                root.addLayout(row)
                # 原版表头墨迹在 y390..400（我们紧贴标题行时是 388）—— 补 2px
                root.addSpacing(2)
            elif compact and direction == Direction.IN:
                pass  # 标题由接收按钮行接管（见 _build_receive_buttons）
            else:
                root.addWidget(self.title_label)

        self.hint = QLabel()
        self.hint.setWordWrap(True)
        if not compact:
            self.hint.setStyleSheet(f"color:{palette.text_muted};")
            root.addWidget(self.hint)

        # 按钮行先建好（compact 接收形态要摆在**表格上方**——原版截图里
        # 「要接收的文件」的按钮在表格和标题之间，不是表格下面）
        buttons_layout = self._build_buttons()

        self.table = QTableWidget(0, len(self.columns))
        self.table.setHorizontalHeaderLabels(self.columns)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        # 原版两张紧凑表都带**网格线**（§2.26 ⑧ / §2.63）；完整形态维持无网格。
        self.table.setShowGrid(bool(compact))
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        self.table.itemDoubleClicked.connect(self._on_double_click)
        # 「接收 / 另存 / 取消」三颗要跟着"有没有选中行"亮灭（原版就是灰字）
        self.table.itemSelectionChanged.connect(self._update_receive_buttons)

        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeToContents)
        if compact:
            # 右栏只有 166px。若所有列都按内容自适应，"等待接收"这种四字状态
            # 会把「名称」压到只剩三个字宽（截成"近平…"）。所以 compact 下把
            # **名称**留成弹性列、其余钉死成窄列，超出部分靠省略号 ——
            # 原版那张表也是这么处理的。
            header.setSectionResizeMode(0, QHeaderView.Stretch)
            if direction == Direction.OUT:
                # ★ §2.62 原版逐列实测（y=460 扫描网格线）：
                #   名称 345..381(37) 类型 382..417(36) 大小 418..453(36)
                #   路径 454..510(57) —— 四列加起来正好 166px。
                for col, width in ((1, 36), (2, 36), (3, 57)):
                    header.setSectionResizeMode(col, QHeaderView.Fixed)
                    self.table.setColumnWidth(col, width)
            else:
                # ★ §2.64 原版接收表是**五列**，可见区只放得下前两列，
                #   后面「大小 / 路径 / 时间」靠**水平滚动条**拖出来看。
                #   所以这里五列全钉死宽度、**不许有 Stretch 列**
                #   （Stretch 会把列压缩到刚好铺满，后三列就永远拖不出来了）。
                for col, width in enumerate(RECV_COLUMN_WIDTHS):
                    header.setSectionResizeMode(col, QHeaderView.Fixed)
                    self.table.setColumnWidth(col, width)
            self.table.setTextElideMode(Qt.ElideRight)
            # §2.61：右栏表格只有 166px，一旦允许换行，"等待接收"/"229.1 KB"
            # 全变成两行，行高翻倍、表格被挤到裁切。原版是一行一个省略号。
            self.table.setWordWrap(False)
            # §2.62 原版行高实测 17px。★ 坑：挂上图标后 Qt 把行高撑到 20px，
            #   `setRowHeight` 也压不住 —— 真凶是竖向表头的
            #   **minimumSectionSize = 20**（样式按"14px 行距 + 边距"算的），
            #   `resizeSection` 会被它夹回 20。必须先把它降到 1。
            vheader = self.table.verticalHeader()
            vheader.setMinimumSectionSize(1)
            vheader.setDefaultSectionSize(17)
            self.table.setIconSize(QSize(12, 12))
            if direction == Direction.IN:
                # 五列总宽 588 > 可视 166 ⇒ 必然出现水平滚动条（原版就有）。
                self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
                # ★ §2.66 原版那条滚动条是**16px 条 + ◀▶ 按钮**，默认 Fusion
                #   风格给的是 10px 浅灰，在满屏淡网格里几乎看不见（用户会以为
                #   "根本没有滚动条"）。形状照原版，**颜色改由皮肤派生**
                #   （§2.111）—— 原先这里是逐像素抄原版薄荷绿的三档值
                #   （#4FD8B6 / #CCF7E7 / #A5EFDA），换成钢蓝皮肤后整条滚动条
                #   和表头都是绿的，跟外壳打架。
                _sb_edge = _shade(palette.primary, 0.30)
                _sb_track = _shade(palette.primary_light, 0.05)
                _sb_handle = _shade(palette.primary, 0.55)
                _sb_handle_hi = _shade(palette.primary, 0.42)
                if getattr(palette, "is_apple", False):
                    # Apple 格局：细胶囊滚动条，不要原版那条 16px 格状条
                    self.table.horizontalScrollBar().setStyleSheet(
                        "QScrollBar:horizontal{background:transparent;height:8px;"
                        "margin:1px 2px;}"
                        f"QScrollBar::handle:horizontal{{background:{palette.border};"
                        "border-radius:3px;min-width:24px;}"
                        "QScrollBar::add-line,QScrollBar::sub-line{width:0;height:0;"
                        "border:none;background:none;}"
                        "QScrollBar::add-page,QScrollBar::sub-page{background:none;"
                        "border:none;}"
                    )
                else:
                    self.table.horizontalScrollBar().setStyleSheet(
                        # ★ 两端按钮要露出来，**必须**在 `QScrollBar:horizontal` 上写
                        #   `margin` 把滑槽两端各让出 13px —— 只给 add-line/sub-line 写
                        #   width 是没用的（它们被挤成 0 宽），1.5.5 实测就是"杆两端
                        #   空白、箭头不存在"。margin 让的是 13 = 按钮宽，高度仍是 16。
                        f"QScrollBar:horizontal{{background:{_sb_track};"
                        f"border:1px solid {_sb_edge};height:16px;"
                        "margin:0px 13px 0px 13px;}"
                        f"QScrollBar::handle:horizontal{{background:{_sb_handle};"
                        f"border:1px solid {_sb_edge};border-radius:0px;min-width:24px;}}"
                        f"QScrollBar::handle:horizontal:hover{{background:{_sb_handle_hi};}}"
                        # 去掉 1px 边框后内容区正好 11x14，与 scroll_arrow_png() 同尺寸
                        f"QScrollBar::sub-line:horizontal{{background:{_sb_track};"
                        f"border:1px solid {_sb_edge};width:11px;height:14px;"
                        "subcontrol-origin:margin;subcontrol-position:left;}"
                        f"QScrollBar::add-line:horizontal{{background:{_sb_track};"
                        f"border:1px solid {_sb_edge};width:11px;height:14px;"
                        "subcontrol-origin:margin;subcontrol-position:right;}"
                        + _arrow_qss()
                        + f"QScrollBar::add-page:horizontal,QScrollBar::sub-page:horizontal{{"
                        f"background:{_sb_track};}}"
                    )
            else:
                # 发送表四列 166px 正好铺满，不用滚。
                self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            # ★ §2.62 原版对照：这一块是**带格子的表格**（外框 + 网格线 +
            #   表头分格 + 表头文字居中），不是一片白。
            #   同时修掉「表头只显示一半」：全局 QSS 给 `QHeaderView::section`
            #   写了 padding:6px，6 + 16(9pt 行高) + 6 = 28 > 表头高度 18
            #   ⇒ 下半截被裁。这里对紧凑表格把 padding 归零。
            self.grid_color = palette.border
            if getattr(palette, "is_apple", False):
                # Apple 格局：无网格线的简洁表格，表头是次要灰小字
                self.table.setStyleSheet(self._apple_table_qss(palette))
            elif direction == Direction.IN:
                # ★ §2.63 原版接收表逐像素采样：表头是**竖向渐变**、粗体字居中，
                #   表头下沿再压一条浅线；网格线极淡 (240,240,240)，不是深灰，
                #   否则整块看着"脏"。
                #   §2.111：三档颜色改由皮肤派生 —— 原先抄的是原版薄荷绿的
                #   #EEFBF9 / #DCF3F0 / #D6EBE8，换成非绿皮肤后表头整块发绿。
                _hdr_top = palette.panel_bg
                _hdr_bot = palette.primary_light
                _hdr_line = _shade(palette.primary_light, -0.12)
                self.table.setStyleSheet(
                    "QTableWidget{font-size:9pt;background:#FFFFFF;"
                    f"border:1px solid {self.grid_color};"
                    "gridline-color:#F0F0F0;}"
                    "QHeaderView::section{"
                    "background:qlineargradient(x1:0,y1:0,x2:0,y2:1,"
                    f"stop:0 {_hdr_top},stop:1 {_hdr_bot});"
                    f"color:{palette.text};font-weight:bold;"
                    f"border:none;border-right:1px solid {_hdr_line};"
                    f"border-bottom:1px solid {_hdr_line};"
                    "padding:0px;font-size:9pt;}"
                )
            else:
                self.table.setStyleSheet(
                    "QTableWidget{font-size:9pt;background:#FFFFFF;"
                    f"border:1px solid {self.grid_color};"
                    f"gridline-color:{self.grid_color};}}"
                    f"QHeaderView::section{{background:{palette.primary_light};"
                    f"color:{palette.text};font-weight:bold;"
                    f"border:none;border-right:1px solid {self.grid_color};"
                    f"border-bottom:1px solid {self.grid_color};"
                    "padding:0px;font-size:9pt;}"
                )
            header.setDefaultAlignment(Qt.AlignCenter)
            if direction == Direction.IN:
                # ★ 原版「名称」表头是**左对齐**的（墨迹 x352，栏左 346 ⇒ 缩进 6px），
                #   「类型」才是居中。全居中会把「名称」推到 x390，跟原版差 38px。
                item0 = self.table.horizontalHeaderItem(0)
                if item0 is not None:
                    item0.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            header.setFixedHeight(18)
        else:
            header.setSectionResizeMode(2, QHeaderView.Stretch)
        if compact and direction == Direction.IN:
            # §2.30：原版「要接收的文件」的按钮在**表格上方**（标题行之下）
            root.addLayout(buttons_layout)
        root.addWidget(self.table, 1)

        if not (compact and direction == Direction.IN):
            root.addLayout(buttons_layout)

        self.refresh()

    # ------------------------------------------------------------------
    # 待处理条目（邀约 / 待发路径）
    # ------------------------------------------------------------------

    def add_offer(self, offer: PendingOffer) -> None:
        """挂一条待决策的文件邀约。"""
        self.offers.append(offer)
        self.refresh()

    def add_offers(self, offers: Sequence[PendingOffer]) -> None:
        self.offers.extend(offers)
        self.refresh()

    def remove_offer(self, offer: PendingOffer) -> None:
        try:
            self.offers.remove(offer)
        except ValueError:
            # 同一个报文序号可能被重复投递；退化成按序号删
            self.offers = [o for o in self.offers if o.packet_no != offer.packet_no]

    def has_offer(self, packet_no: int) -> bool:
        return any(o.packet_no == packet_no for o in self.offers)

    def offer_count(self) -> int:
        """还有几条邀约没处理完（聊天窗决定"接收区要不要收回去"用）。"""
        return len(self.offers)

    def offer_items(self) -> list[OfferItem]:
        """当前所有待决策的 ``(邀约, 附件)`` 行（"全部接收 / 全部拒收"用它）。"""
        return [(offer, att) for offer in self.offers for att in offer.attachments]

    def add_pending(self, paths: Sequence[str]) -> list[str]:
        """把本地路径加入待发送队列，返回**本次真正新增**的那些。

        去重以绝对路径为准 —— 同一个文件拖两次不该在列表里出现两行。
        """
        added: list[str] = []
        known = {os.path.abspath(p) for p in self.pending}
        for raw in paths:
            path = os.path.abspath(raw)
            if path in known:
                continue
            known.add(path)
            self.pending.append(path)
            added.append(path)
        if added:
            self.refresh()
        return added

    def pending_paths(self) -> list[str]:
        return list(self.pending)

    def remove_pending(self, paths: Sequence[str]) -> None:
        drop = {os.path.abspath(p) for p in paths}
        self.pending = [p for p in self.pending if os.path.abspath(p) not in drop]
        self.refresh()

    def clear_pending(self) -> None:
        self.pending.clear()
        self.refresh()

    # ------------------------------------------------------------------
    # 按钮
    # ------------------------------------------------------------------

    def _build_buttons(self) -> QVBoxLayout:
        """紧凑形态按原版分两行 / 完整形态一行。"""
        outer = QVBoxLayout()
        outer.setSpacing(2)

        if self.compact and self.direction == Direction.IN:
            outer.addLayout(self._build_receive_buttons())
        elif self.compact and self.direction == Direction.OUT:
            # 原版「发送文件监视」没有按钮行 —— 增删入口是标题行的
            # 「目录 | 文件 | 取消」链接（§2.26 ⑧），见 :meth:`_title_link_activated`。
            pass
        else:
            # 先建按钮行（它会把自己登记进 self._buttons），再把限速行插到最上面
            outer.addLayout(self._build_full_buttons())
            outer.insertLayout(0, self._build_limit_row())
        return outer

    def _small_bordered_button(self, text: str, tip: str, handler) -> QToolButton:
        """右栏标题区那几颗**带边框的格状小按钮**（监视 / 目录 / 文件 / 取消）。

        §2.26 ⑧ 放大原版截图实证：和表头格子同款样式，不是蓝色文字链接。
        min-width:0 —— 全局 QSS 给 QToolButton 的 min-width 会把小格子
        撑到 39px 一颗，标题就被挤到截字。

        §2.62：尺寸钉成 **26×20**（原版四颗各占 26px、与标题同一行共 20px 高）。
        """
        btn = QToolButton()
        btn.setText(text)
        btn.setToolTip(tip)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setFixedSize(26, 20)
        p = getattr(self, "palette", None)
        if p is not None and getattr(p, "is_apple", False):
            # Apple 格局：圆角浅描边小按钮（不再复刻原版直角格）
            btn.setStyleSheet(
                f"QToolButton{{min-width:0;border:1px solid {p.border};"
                f"background:{p.panel_bg};color:{p.text};"
                "border-radius:6px;padding:0px;font-size:8pt;}"
                f"QToolButton:hover{{background:{p.primary_light};}}"
            )
        else:
            # 原版这四颗是**白底 + 深灰 1px 边框**的小方块（§2.62 采样：边框像素
            # ≈ (103,108,104)），和表头格子同款。用皮肤 border 太淡，在白底栏里
            # 几乎看不出是按钮，所以单独给一档中间灰。
            btn.setStyleSheet(
                # ★ §2.66：**必须显式写 border-radius:0px** —— 全局 QSS 给 QToolButton
                #   带圆角，局部样式没声明的属性会从全局继承，于是这四颗变成圆角
                #   小胶囊；原版是直角格子（跟表头格子同款）。边框色也按原版采样
                #   压深到 #676C68（#A9A9A9 是系统灰，在白底栏里淡到看不出）。
                "QToolButton{min-width:0;border:1px solid #676C68;background:#FFFFFF;"
                "border-radius:0px;padding:0px;font-size:9pt;}"
                "QToolButton:hover{background:#EFF6FC;}"
            )
        btn.clicked.connect(lambda _=False: handler())
        return btn

    def _title_link_activated(self, href: str) -> None:
        """标题行「目录 | 文件 | 取消」三个链接的分发（原版同款交互）。"""
        if href == "#folder":
            self.addFolderRequested.emit()
        elif href == "#file":
            self.addFilesRequested.emit()
        elif href == "#cancel":
            self._cancel_selection()

    def _cancel_selection(self) -> None:
        """「取消」：选中的待发路径 → 移出队列；选中的任务 → 取消传输。"""
        pending: list[str] = []
        uids: list[str] = []
        for kind, obj in self._selected_entries():
            if kind == _ROW_PENDING:
                pending.append(obj)
            elif kind == _ROW_TASK:
                uids.append(obj.uid)
        if pending:
            self.removePendingRequested.emit(pending)
        for uid in uids:
            self.app.cancel_transfer(uid)
        if pending or uids:
            self.refresh()

    def _build_limit_row(self) -> QHBoxLayout:
        """原版「文件传送监视」窗里的「限速值 [    ] 应用限速值」。

        只在**完整形态**出现 —— 紧凑形态是聊天窗右侧那条 161px 的窄栏，
        塞不下输入框，原版那里也确实没有（原版把它放在独立的监视窗里）。
        """
        row = QHBoxLayout()
        row.setSpacing(4)

        label = QLabel(tr("限速值"))
        label.setToolTip(_LIMIT_TIP)

        self.limit_spin = make_number_spin(
            minimum=0,
            maximum=LIMIT_RANGE,
            step=100,
            zero_text="不限制",
            tooltip=_LIMIT_TIP,
            width=88,
        )
        self.limit_spin.setValue(int(getattr(self.app, "send_speed_limit", 0) or 0))

        self.limit_button = QPushButton(tr("应用限速值"))
        self.limit_button.setToolTip(_LIMIT_TIP)
        self.limit_button.clicked.connect(
            lambda _=False: self.speedLimitApplied.emit(self.limit_spin.value())
        )
        self._buttons.append(self.limit_button)

        row.addWidget(label)
        row.addWidget(self.limit_spin)
        row.addWidget(self.limit_button)
        row.addStretch(1)
        return row

    def set_speed_limit(self, limit: int) -> None:
        """外部（引擎/配置）改了限速值后回填控件。"""
        spin = getattr(self, "limit_spin", None)
        if spin is not None:
            spin.setValue(max(0, min(LIMIT_RANGE, int(limit))))

    def _make_button(self, text: str, tip: str, slot, primary: bool = False) -> QPushButton:
        btn = QPushButton(text)
        btn.setToolTip(tip)
        if primary:
            btn.setObjectName("primary")
        if self.compact:
            # 右栏窄，按钮必须能压到三四十像素还不截字
            if getattr(self.palette, "is_apple", False):
                btn.setStyleSheet("padding:1px 2px;font-size:8pt;border-radius:6px;")
            else:
                btn.setStyleSheet("padding:1px 2px;font-size:7.5pt;border-radius:2px;")
        btn.clicked.connect(lambda _=False: slot())
        self._buttons.append(btn)
        return btn

    def _recv_button(self, text: str, tip: str, slot, *, single: bool = False) -> QPushButton:
        """「要接收的文件」上的格子按钮（§2.63，原版逐像素复刻）。

        原版是**系统灰底方块**：1px 灰边 + 白色面 + 直角 + 宋体 9pt **粗体**
        黑字；四字宽 53px、两字宽 30px、高 20px。全部绿色高亮、圆角、7.5pt
        那套是 1.5.2 的臆造，用户点名嫌丑。

        ``single=True`` 的三颗（接收 / 另存 / 取消）是"选中才生效"的 ——
        原版里没有选中行时它们是**灰字禁用态**，由
        :meth:`_update_receive_buttons` 统一控制。
        """
        btn = QPushButton(text)
        btn.setToolTip(tip)
        if getattr(self.palette, "is_apple", False):
            # Apple 格局：圆角描边小按钮（主色浅底 hover）
            p = self.palette
            _f = QFont()
            _f.setPointSize(8)
            _f.setWeight(QFont.Weight.DemiBold)
            btn.setFont(_f)
            width = max(34, QFontMetrics(_f).horizontalAdvance(text) + 12)
            btn.setMinimumWidth(width)
            btn.setMaximumWidth(width + 20)
            btn.setFixedHeight(RECV_BUTTON_H)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setStyleSheet(
                f"QPushButton{{padding:0px;border:1px solid {p.border};"
                f"border-radius:6px;color:{p.text};background:{p.panel_bg};}}"
                f"QPushButton:hover{{background:{p.primary_light};}}"
                f"QPushButton:pressed{{background:{p.primary_light};}}"
                f"QPushButton:disabled{{color:{p.text_muted};"
                f"background:{p.window_bg};border-color:{p.border};}}"
            )
        else:
            _f = QFont("SimSun", 9)
            _f.setBold(True)
            # 字体必须 setFont：QSS 的 font-family 会挑宽字体，四字就被截成三个半
            btn.setFont(_f)
            # 宽度按字宽算：Qt 的宋体粗体比 GDI 宽 1px/字（原版 4 字 53px），
            # 所以这里只留 2px 边框余量，多出来的空隙交给布局均分（见下面 grow）
            width = max(28, QFontMetrics(_f).horizontalAdvance(text) + 2)
            btn.setMinimumWidth(width)
            # 允许长一点点：第二行四颗**没有 stretch**，布局会把剩下的几个像素
            # 均分给它们 —— 原版那一行是从栏左铺到栏右、一颗不空的。
            btn.setMaximumWidth(width + 24)
            btn.setFixedHeight(RECV_BUTTON_H)
            btn.setCursor(Qt.PointingHandCursor)
            # ★ 这里**不能**写 `min-width:0`：QSS 的 min-width 会盖掉
            #   setFixedSize，布局就敢把「接收」压到 28px（实测过）。
            btn.setStyleSheet(
                "QPushButton{padding:0px;border:1px solid #A9A9A9;"
                "border-radius:0px;color:#000000;"
                "background:qlineargradient(x1:0,y1:0,x2:0,y2:1,"
                "stop:0 #FFFFFF,stop:1 #F1F1F1);}"
                "QPushButton:hover{background:#EAF4FE;}"
                "QPushButton:pressed{background:#D8E9F8;}"
                "QPushButton:disabled{color:#9A9A9A;background:#F4F4F4;}"
            )
        btn.clicked.connect(lambda _=False: slot())
        self._buttons.append(btn)
        if single:
            self._recv_single_buttons.append(btn)
        return btn

    def _build_receive_buttons(self) -> QVBoxLayout:
        """「要接收的文件」——照原版 1:1（§2.63）。

        原版实测（用户并排截图左半边，窗口 513×494，右栏内容 x345..511）：

        ==========  ============================================================
        第 1 行      y79..98。「要接收的文件」蓝色粗体自 x348 起（左边距 3px），
                     「全部接收」x426..478、「接收」x481..510 —— 两颗**右对齐**，
                     和标题同一行
        第 2 行      y99..118。「全部另存」x346..398、「全部拒收」399..451、
                     「另存」452..481、「取消」482..511 —— 四颗**紧挨着铺满整行**
        ==========  ============================================================

        注意第二行最后一颗是「取消」不是「拒收」（原版原话）；
        「拒收」只有「全部拒收」才有。
        """
        self._buttons = []
        self._recv_single_buttons: list[QPushButton] = []
        outer = QVBoxLayout()
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 0, 0, 0)
        row1.setSpacing(0)
        if self.title_label is not None:
            row1.addSpacing(3)          # 原版标题墨迹从 x348 起（栏左 345）
            row1.addWidget(self.title_label)
        row1.addStretch(1)              # 标题贴左、按钮贴右
        row1.addWidget(self._recv_button(
            tr("全部接收"), tr("接收本会话全部待接收文件"), self._emit_accept_all))
        row1.addSpacing(2)              # 原版两颗之间空 2px（x479..480）
        row1.addWidget(self._recv_button(
            tr("接收"), tr("接收选中的文件"), self._emit_accept, single=True))

        row2 = QHBoxLayout()
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(0)              # 四颗紧挨着：398|399、451|452、481|482
        row2.addWidget(self._recv_button(
            tr("全部另存"), tr("把全部待接收文件另存到指定目录"), self._emit_save_all_as))
        row2.addWidget(self._recv_button(
            tr("全部拒收"), tr("拒收本会话全部待接收文件"), self._emit_reject_all))
        row2.addWidget(self._recv_button(
            tr("另存"), tr("把选中的文件另存到指定目录"), self._emit_save_as, single=True))
        row2.addWidget(self._recv_button(
            tr("取消"), tr("取消选中的接收"), self._emit_reject, single=True))
        # 这一行**不放 stretch**：让 Qt 把剩下的几个像素均分给四颗按钮，
        # 铺满整行（原版四颗从栏左一直排到栏右，一颗不空）。

        outer.addLayout(row1)
        outer.addLayout(row2)
        return outer

    def _update_receive_buttons(self) -> None:
        """没选中任何行时，「接收 / 另存 / 取消」三颗置灰（原版就是这样）。

        原版截图里这三颗的字是灰的、「全部接收 / 全部另存 / 全部拒收」是黑的 ——
        因为"收哪一个 / 存哪一个 / 取消哪一个"必须先选中一行，按全部处理的是
        另外三颗。1.5.2 之前它们是常亮的，点了才在代码里退化成"作用于全部"。
        """
        singles = getattr(self, "_recv_single_buttons", None)
        if not singles:
            return
        enabled = bool(self._row_items) and bool(self._selected_entries())
        for btn in singles:
            btn.setEnabled(enabled)

    def _build_send_queue_buttons(self) -> QHBoxLayout:
        """完整形态的队列增删按钮行。

        紧凑形态**不走这里**：原版聊天窗右栏的增删入口是标题行的
        「目录 | 文件 | 取消」文字链接（§2.26 ⑧），见 :meth:`_title_link_activated`。
        """
        self._buttons = []
        row = QHBoxLayout()
        row.setSpacing(2)
        specs = [
            ("添加文件", "把文件加入待发送队列", self.addFilesRequested.emit),
            ("添加目录", "把文件夹加入待发送队列", self.addFolderRequested.emit),
            (None, "", None),
            ("移除", "把选中项移出待发送队列", self._emit_remove_pending),
            ("清空", "清空整个待发送队列", self.clearPendingRequested.emit),
        ]
        for text, tip, slot in specs:
            if text is None:
                row.addStretch(1)
                continue
            btn = self._make_button(text, tip, slot)
            if self.compact:
                btn.setMinimumWidth(0)
            row.addWidget(btn)
        return row

    def _build_full_buttons(self) -> QHBoxLayout:
        self._buttons = []
        row = QHBoxLayout()
        row.setSpacing(4)
        row.addWidget(self._make_button("清除已完成", "从列表移除已完成的任务", self.clear_done))
        row.addStretch(1)
        row.addWidget(self._make_button("取消选中", "取消选中的传输", self.cancel_selected))
        row.addWidget(self._make_button("重发选中", "重新发送选中的任务", self.resend_selected, primary=True))
        return row

    # ------------------------------------------------------------------
    # 行模型
    # ------------------------------------------------------------------

    def _tasks(self) -> list[TransferTask]:
        tasks = list(self.app.all_transfers())
        if self.peer_ip is not None:
            tasks = [t for t in tasks if t.peer_ip == self.peer_ip]
        if self.direction is not None:
            tasks = [t for t in tasks if t.direction == self.direction]
        # 新任务排在上面
        return sorted(tasks, key=lambda t: t.started_at or 0, reverse=True)

    def _collect_rows(self) -> list[tuple[str, object]]:
        """按"这块面板该显示什么"收集行。

        ★★ 2026-10-26 用户报的 bug：`接收完 A → 再收到 B` 时，A 又出现在
        「要接收的文件」里。根因是这里原来是 **`if` + `if/else`**（第二个是独立的
        `if`，不是 `elif`）：紧凑接收面板收完 offers 之后，`else` 分支照样执行，
        把**该会话所有 IN 传输任务（含 DONE 的）**也拼进表格。等下一个邀约让
        面板重新可见时，`refresh()` 又把那些已完成的老任务画出来 —— 用户看到的
        就是"前面接收过的文件又回到待接收列表"。

        现在的规则：
          * 紧凑接收面板 = **待决策的邀约** + **正在传的任务**（PENDING/ACTIVE），
            **已完成/已失败/已取消的一律不列**（它们的信息在消息区那行
            「文件 X 接收完成， 保存路径：“…”」里，§2.70）；
          * 紧凑发送面板 = 只列还没发出去的待发队列（§2.64，连进行中的也不列）；
          * 完整形态 = 全部任务（那是「文件传送监视」，本来就该看到历史）。
        """
        rows: list[tuple[str, object]] = []
        if self.compact and self.direction == Direction.IN:
            # 待决策的排在最上面，用户一进来看到的就是"有东西等我处理"。
            # **一行一个文件** —— 原版就是这样，也才能只收其中几个。
            for offer in reversed(self.offers):
                rows.extend((_ROW_OFFER, (offer, att)) for att in offer.attachments)
            # 正在下载的留在表里（能看进度），但**收完就不许再出现**
            rows.extend(
                (_ROW_TASK, t)
                for t in self._tasks()
                if t.state in (TransferState.PENDING, TransferState.ACTIVE)
            )
        elif self.compact and self.direction == Direction.OUT:
            # ★ §2.64 用户实测：原版点了「发送(S)」之后，文件就从右下角这块
            #   **消失**了（进度去「文件传送监视」看）。这里只列"还没发出去的
            #   待发队列"，**不列传输任务** —— 以前把 task 也拼进来，发过的
            #   文件会一条条堆在面板里，越堆越长。
            rows.extend((_ROW_PENDING, p) for p in self.pending)
        else:
            rows.extend((_ROW_TASK, t) for t in self._tasks())
        return rows

    def refresh(self) -> None:
        rows = self._collect_rows()
        self._row_items = rows

        self._rows.clear()
        # ★ §2.62：原版这张紧凑表**空着也画满网格线**（VCL 的 TStringGrid 行为）。
        #   Qt 只给"有单元格的区域"画网格，空表就是一片白 —— 补几行**没有
        #   item** 的占位行把网格撑出来。占位行不在 `_row_items` 里，
        #   所有按行索引取数据的地方（_selected_entries / _entry_at /
        #   _on_double_click）都做过 `row < len(_row_items)` 边界检查，读不到它们。
        count = len(rows)
        if self.compact:
            # 按可视高度补满，**正好填满**才不会冒出竖向滚动条（滚动条一出来
            # 就占掉 10px，「名称」列被挤窄 10px）。
            fill = self._rows_that_fit()
            count = max(count, fill)
        self.table.setRowCount(count)
        # ★★ §2.68 `setRowCount()` **不会清掉已有单元格里的 item**：队列从 1 条变成
        #   0 条时，占位行数照样铺满可视区（行数没变），旧 item 就留在屏幕上 ——
        #   用户看到的就是"发送完右下角还留着一条记录，关掉聊天窗重开才消失"。
        #   `clearContents()` 只清单元格和选中项，不动表头、不动行高。
        self.table.clearContents()
        if self.compact:
            for row in range(count):
                self.table.setRowHeight(row, 17)
        for row, (kind, obj) in enumerate(rows):
            if kind == _ROW_TASK:
                self._rows[obj.uid] = row
            self._fill_row(row, kind, obj)

        if not self.compact:
            active = sum(
                1 for t in self._tasks()
                if t.state in (TransferState.ACTIVE, TransferState.PENDING)
            )
            self.hint.setText(tr('共 {0} 个任务（{1} 个进行中）').format(len(rows), active))
            self.hint.setVisible(True)
        else:
            self.hint.setVisible(False)

        # 建表/清表会把选中态清掉，三颗"选中才生效"的按钮要跟着重算（§2.63）
        self._update_receive_buttons()

    #: 上一次算占位行时的可视高度（避免 resize 抖动反复重建表格）
    _grid_fill_h: int = -1

    def _rows_that_fit(self) -> int:
        """当前可视高度能放几行（17px 一行）。

        ★ 坑（§2.64）：接收表五列超出可视区 ⇒ 会冒出一条**水平**滚动条，
        它一来就把可视高度吃掉十几像素。第一次 refresh 时那条滚动条还没
        显示出来，`viewport().height()` 偏大 ⇒ 多补一行 ⇒ 又顶出**竖向**
        滚动条（再把「名称」列挤窄 10px）。所以这里主动按"即将出现的水平
        滚动条"把高度扣掉。
        """
        table = self.table
        avail = table.viewport().height()
        if avail <= 0:
            return 4
        hbar = table.horizontalScrollBar()
        if (table.horizontalScrollBarPolicy() != Qt.ScrollBarAlwaysOff
                and not hbar.isVisible()):
            avail -= hbar.sizeHint().height()
        return max(1, avail // 17)

    @property
    def item_row_count(self) -> int:
        """**真实数据行数**（不含为了画网格补的占位行，§2.62）。

        ``table.rowCount()`` 在紧凑形态下会被补到"刚好铺满可视区"，
        所以判"队列里有几条"必须走这个属性。
        """
        return len(self._row_items)

    def resizeEvent(self, event) -> None:  # noqa: N802
        """可视高度变了就重算占位行，让网格始终铺满（§2.62）。"""
        super().resizeEvent(event)
        if not self.compact or not hasattr(self, "table"):
            return
        avail = self.table.viewport().height()
        if avail <= 0 or abs(avail - self._grid_fill_h) < 4:
            return
        self._grid_fill_h = avail
        self.refresh()
    def update_task(self, task: TransferTask) -> None:
        """增量更新一行（进度回调会高频调用，避免整表重建）。"""
        if self.compact and self.direction == Direction.OUT:
            # 这张表只列「待发送」，不列传输任务（§2.64）⇒ 进度回调对它无意义。
            # **必须早退**：否则每次进度回调都走 "row is None -> refresh()"，
            # 一个大文件传下来会把整张表重建几百次。
            return
        if self.peer_ip is not None and task.peer_ip != self.peer_ip:
            return
        if self.direction is not None and task.direction != self.direction:
            return
        row = self._rows.get(task.uid)
        if row is None or row >= self.table.rowCount():
            self.refresh()
            return
        self._fill_row(row, _ROW_TASK, task)

    def _fill_row(self, row: int, kind: str, obj) -> None:
        out_compact = self.compact and self.direction == Direction.OUT
        in_compact = self.compact and self.direction == Direction.IN
        if kind == _ROW_OFFER:
            offer, att = obj
            task = None
            if in_compact:
                # §2.64 五列：名称 / 类型 / 大小 / 路径 / 时间。还没接收 ⇒
                # 路径留空；时间填**邀约到达**的时刻（原版这一列就是这个意思）。
                values = [
                    att.name,
                    tr("文件夹") if att.is_directory else tr("文件"),
                    att.human_size(),
                    "",
                    _recv_time(getattr(offer, "received_at", 0.0)),
                ]
            else:
                values = [att.name, att.human_size(), _OFFER_STATUS]
            tip_path = att.name
        elif kind == _ROW_PENDING:
            task = None
            if out_compact:
                # §2.26 ⑧ 四列：名称 / 类型 / 大小 / 路径
                is_dir = os.path.isdir(obj)
                values = [
                    os.path.basename(obj),
                    tr("文件夹") if is_dir else tr("文件"),
                    "" if is_dir else _pending_size_value(obj),
                    obj,
                ]
            else:
                values = [os.path.basename(obj), _pending_size(obj), _PENDING_STATUS]
            tip_path = obj
        elif self.compact:
            task = obj
            if out_compact:
                # 四列没有独立的「状态」列：进行中的把百分比并进大小列，
                # 状态放进 tooltip 并用行色区分（§2.26 ⑧）。
                size = obj.attachment.human_size()
                if obj.state in (TransferState.ACTIVE, TransferState.PENDING):
                    size = f"{size} ({obj.percent:.0f}%)"
                values = [
                    obj.attachment.name,
                    "文件",
                    size,
                    obj.local_path or "",
                ]
            elif in_compact:
                values = [
                    obj.attachment.name,
                    tr("文件夹") if obj.attachment.is_directory else tr("文件"),
                    obj.attachment.human_size(),
                    obj.local_path or "",
                    _recv_time(obj.finished_at or obj.started_at),
                ]
            else:
                values = [
                    obj.attachment.name,
                    obj.attachment.human_size(),
                    self._state_text(obj),
                ]
            tip_path = obj.local_path or obj.attachment.name
        else:
            task = obj
            arrow = tr("⬆ 发送") if obj.direction == Direction.OUT else tr("⬇ 接收")
            peer = self.app.peer(obj.peer_ip)
            peer_label = peer.display_name if peer else obj.peer_ip
            values = [
                arrow,
                peer_label,
                obj.attachment.name,
                obj.attachment.human_size(),
                f"{obj.percent:.0f}%",
                obj.describe_speed(),
                obj.describe_eta(),
                _STATE_LABELS.get(obj.state, str(obj.state)),
                elapsed_label(
                    (obj.finished_at or _now()) - obj.started_at if obj.started_at else 0
                ),
            ]
            tip_path = obj.local_path or obj.attachment.name

        last_col = len(values) - 1
        name_col = 0 if self.compact else 2
        if out_compact or in_compact:
            # 两张紧凑表都没有独立的「状态」列（原版只有名称/类型/大小/路径）：
            # 状态与进度放进 tooltip，行色区分（§2.26 ⑧ / §2.63）
            status_col = 0
        else:
            status_col = last_col if self.compact else 7
        for col, text in enumerate(values):
            item = self.table.item(row, col)
            if item is None:
                item = QTableWidgetItem()
                self.table.setItem(row, col, item)
            item.setText(text)
            item.setData(Qt.UserRole, task.uid if task is not None else None)
            if col == status_col:
                item.setForeground(self._entry_color(kind, task))
                item.setToolTip(self._entry_tooltip(kind, task))
            if col == name_col:
                item.setToolTip(tip_path)
            if in_compact:
                # §2.63：名称前面挂**文档小图标**、名字用纯蓝（原版像链接列表），
                # 「类型」列也是蓝的；做完的/失败的任务让状态色盖过蓝色。
                item.setIcon(self._row_icon(kind, obj) if col == 0 else QIcon())
                if col == 1 or kind == _ROW_OFFER:
                    link = (
                        self.palette.primary
                        if getattr(self.palette, "is_apple", False)
                        else RECV_LINK_COLOR
                    )
                    item.setForeground(QColor(link))
                if col == 1:
                    # 原版的「文件 / 文件夹」在类型列里**居中**（墨迹 x470，
                    # 单元格 461..505 ⇒ 左右各留 10px）
                    item.setTextAlignment(Qt.AlignCenter)

    def _row_icon(self, kind: str, obj) -> QIcon:
        """接收表首列的小图标：文件夹用文件夹、其余用文档（§2.63）。"""
        is_dir = False
        if kind == _ROW_OFFER:
            is_dir = bool(obj[1].is_directory)
        elif kind == _ROW_PENDING:
            is_dir = os.path.isdir(obj)
        elif obj is not None:
            is_dir = bool(obj.attachment.is_directory)
        color = (
            self.palette.text_muted
            if getattr(self.palette, "is_apple", False)
            else "#5A5A5A"
        )
        return make_icon("folder" if is_dir else "file", color, size=12)

    def _state_text(self, task: TransferTask) -> str:
        label = _STATE_LABELS.get(task.state, str(task.state))
        if task.state in (TransferState.ACTIVE, TransferState.PENDING):
            return f"{label} {task.percent:.0f}%"
        return label

    def _entry_color(self, kind: str, task: Optional[TransferTask]) -> QColor:
        p = self.palette
        if kind == _ROW_OFFER:
            return QColor(p.accent)          # 待决策 → 强调色，催一下
        if kind == _ROW_PENDING:
            return QColor(p.text_muted)      # 只是排队，不吵
        if task is None:
            return QColor(p.text_muted)
        if task.state == TransferState.DONE:
            if getattr(p, "is_apple", False):
                return QColor("#4CD97A" if p.dark else "#1E8E3E")
            return QColor("#43a047")
        if task.state == TransferState.FAILED:
            return QColor(p.accent)
        if task.state == TransferState.CANCELLED:
            return QColor(p.text_muted)
        return QColor(p.primary_dark)

    def _entry_tooltip(self, kind: str, task: Optional[TransferTask]) -> str:
        if kind == _ROW_OFFER:
            # 原版第二行最后一颗叫「取消」（不是「拒收」），提示跟着改口
            return tr('{0} · 选中后点「接收」开始下载，或点「取消」退回').format(_OFFER_STATUS)
        if kind == _ROW_PENDING:
            return "点右下「发送(S)」把这些文件发给对方"
        if task is None:
            return ""
        if task.state == TransferState.FAILED:
            return task.error or _STATE_LABELS.get(task.state, "")
        if task.state in (TransferState.ACTIVE, TransferState.PENDING):
            # 紧凑形态只有「名称 / 大小 / 状态」三列，右栏 161px 塞不下一个
            # "剩余 3 分 07 秒"（会立刻把文件名挤成"近平…"）。原版那张表也是
            # 三列格 + 独立监视窗，所以速率与剩余时间放**悬停提示**里 ——
            # 不占宽度，鼠标一停就能看到。
            parts: list[str] = []
            if task.attachment.size:
                parts.append(f"{task.percent:.1f}%")
            speed = task.describe_speed()
            if speed != "-":
                parts.append(speed)
            eta = task.describe_eta()
            if eta != "-":
                parts.append(tr('剩余 {0}').format(eta))
            return " · ".join(parts) or _STATE_LABELS.get(task.state, "")
        return _STATE_LABELS.get(task.state, "")

    # ------------------------------------------------------------------
    # 选中 / 右键
    # ------------------------------------------------------------------

    def _selected_entries(self) -> list[tuple[str, object]]:
        out: list[tuple[str, object]] = []
        selection = self.table.selectionModel()
        if selection is None:
            return out
        for index in selection.selectedRows():
            row = index.row()
            if 0 <= row < len(self._row_items):
                out.append(self._row_items[row])
        return out

    def _selected_uids(self) -> list[str]:
        return [obj.uid for kind, obj in self._selected_entries() if kind == _ROW_TASK]

    def selected_task(self) -> Optional[TransferTask]:
        uids = self._selected_uids()
        return self._find_task(uids[0]) if uids else None

    def _find_task(self, uid: str) -> Optional[TransferTask]:
        for task in self.app.all_transfers():
            if task.uid == uid:
                return task
        return None

    def _task_for_row(self, row: int) -> Optional[TransferTask]:
        if not (0 <= row < len(self._row_items)):
            return None
        kind, obj = self._row_items[row]
        return obj if kind == _ROW_TASK else None

    def _entry_for_row(self, row: int) -> Optional[tuple[str, object]]:
        if 0 <= row < len(self._row_items):
            return self._row_items[row]
        return None

    # ---- 紧凑接收：选中项的取用 ----

    def _offer_items_for_action(self) -> list[OfferItem]:
        """选中的 ``(邀约, 附件)`` 行；一个都没选就当成"全部"。

        （空选中时点按钮什么都不发生是很糟的交互 —— 原版也是选中行才生效，
        但它默认会选中第一行；这里用"退化成全部"达到同样的效果。）
        """
        picked = [obj for kind, obj in self._selected_entries() if kind == _ROW_OFFER]
        return picked or self.offer_items()

    def _pending_for_action(self) -> list[str]:
        picked = [obj for kind, obj in self._selected_entries()
                  if kind == _ROW_PENDING]
        return picked or list(self.pending)

    def _emit_accept(self) -> None:
        items = self._offer_items_for_action()
        if items:
            self.acceptRequested.emit(items)

    def _emit_accept_all(self) -> None:
        items = self.offer_items()
        if items:
            self.acceptRequested.emit(items)

    def _emit_save_as(self) -> None:
        items = self._offer_items_for_action()
        if items:
            self.saveAsRequested.emit(items)

    def _emit_save_all_as(self) -> None:
        items = self.offer_items()
        if items:
            self.saveAsRequested.emit(items)

    def _emit_reject(self) -> None:
        items = self._offer_items_for_action()
        if items:
            self.rejectRequested.emit(items)

    def _emit_reject_all(self) -> None:
        if self.offers:
            self.rejectRequested.emit(self.offer_items())

    def _emit_remove_pending(self) -> None:
        paths = self._pending_for_action()
        if paths:
            self.removePendingRequested.emit(paths)

    def _on_double_click(self, item: QTableWidgetItem) -> None:
        entry = self._entry_for_row(item.row())
        if entry is None:
            return
        kind, obj = entry
        if kind == _ROW_OFFER:
            self.acceptRequested.emit([obj])
            return
        if kind == _ROW_PENDING:
            reveal_in_file_manager(obj)
            return
        if not obj.local_path:
            return
        reveal_in_file_manager(obj.local_path)

    def _context_menu(self, pos) -> None:
        row = self.table.rowAt(pos.y())
        entry = self._entry_for_row(row)
        if entry is None:
            return
        kind, obj = entry

        menu = QMenu(self)
        if kind == _ROW_OFFER:
            menu.addAction(tr("接收"), lambda: self.acceptRequested.emit([obj]))
            menu.addAction(tr("另存到…"), lambda: self.saveAsRequested.emit([obj]))
            menu.addAction(tr("拒收"), lambda: self.rejectRequested.emit([obj]))
            menu.exec(self.table.viewport().mapToGlobal(pos))
            return
        if kind == _ROW_PENDING:
            menu.addAction(tr("在文件夹中显示"), lambda: reveal_in_file_manager(obj))
            menu.addAction(tr("移出队列"), lambda: self.removePendingRequested.emit([obj]))
            menu.exec(self.table.viewport().mapToGlobal(pos))
            return

        task = obj
        if os.path.exists(task.local_path or ""):
            menu.addAction(tr("打开文件"), lambda: reveal_in_file_manager(task.local_path))
        if task.direction == Direction.IN:
            menu.addAction(tr("打开所在文件夹"), lambda: reveal_in_file_manager(task.local_path))
        if task.state in (TransferState.ACTIVE, TransferState.PENDING):
            menu.addAction(tr("取消"), lambda: self.app.cancel_transfer(task.uid))
        if task.direction == Direction.OUT:
            menu.addAction(tr("重发"), lambda: self.app.resend_transfer(task.uid))
        menu.addSeparator()
        menu.addAction(tr("从列表移除"), lambda: self._remove(task.uid))
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _remove(self, uid: str) -> None:
        self.app.engine.remove_task(uid)
        self.refresh()

    # ------------------------------------------------------------------
    # 完整形态的动作
    # ------------------------------------------------------------------

    def open_selected(self) -> None:
        task = self.selected_task()
        if task is not None and task.local_path:
            reveal_in_file_manager(task.local_path)

    def cancel_selected(self) -> None:
        for uid in self._selected_uids():
            self.app.cancel_transfer(uid)
        self.refresh()

    def resend_selected(self) -> None:
        for uid in self._selected_uids():
            self.app.resend_transfer(uid)
        self.refresh()

    def clear_done(self) -> None:
        self.app.engine.clear_finished_tasks()
        self.refresh()

    def selection_uid(self) -> Optional[str]:
        uids = self._selected_uids()
        return uids[0] if uids else None

    # ------------------------------------------------------------------

    def apply_palette(self, palette: Palette) -> None:
        """换肤：只更新引用与标题条样式，表格内容由调用方重刷。"""
        self.palette = palette
        if self.title_label is not None:
            if self.compact and self.direction == Direction.OUT:
                # OUT 紧凑态的标题是纯粗体文字，不进色块样式（§2.26 ⑧）
                if getattr(palette, "is_apple", False):
                    self.title_label.setFont(self._title_font(palette))
                self.title_label.setStyleSheet(
                    f"color:{palette.text};font-weight:600;font-size:9pt;"
                    "border:none;background:transparent;padding:0;"
                )
            else:
                if self.compact and getattr(palette, "is_apple", False):
                    self.title_label.setFont(self._title_font(palette))
                self._style_title()
        if not self.compact:
            self.hint.setStyleSheet(f"color:{palette.text_muted};")
        if hasattr(self, "table") and getattr(palette, "is_apple", False):
            self.table.setStyleSheet(self._apple_table_qss(palette))

    @staticmethod
    def _title_font(palette) -> QFont:
        """Apple 格局的面板小标题字体（系统 UI 字体、半粗、10pt）。"""
        f = QFont()
        f.setPointSize(10)
        f.setWeight(QFont.Weight.DemiBold)
        return f

    @staticmethod
    def _apple_table_qss(p: Palette) -> str:
        """Apple 格局的紧凑表格：无网格线、表头次要灰小字、选中是浅主题底。"""
        return (
            f"QTableWidget{{font-size:9pt;background:{p.panel_bg};"
            f"alternate-background-color:{p.panel_bg};color:{p.text};"
            f"border:none;gridline-color:{p.border};"
            f"selection-background-color:{p.primary_light};"
            f"selection-color:{p.text};}}"
            f"QTableWidget::item:selected{{background-color:{p.primary_light};"
            f"color:{p.text};}}"
            f"QHeaderView::section{{background:{p.window_bg};"
            f"color:{p.text_muted};font-weight:600;font-size:8pt;"
            f"border:none;border-bottom:1px solid {p.border};padding:0px;}}"
        )

    def _style_title(self) -> None:
        if self.title_label is None:
            return
        p = self.palette
        if self.compact and self.direction == Direction.OUT:
            # ★ §2.66 原版「发送文件监视|目录|文件|取消」这一行，**带框的格子只有
            #   四颗按钮**；「发送文件」本身是无框纯文字、不加粗、与按钮同字号
            #   （5x 放大截图逐像素确认）。原来这里画成 primary_light 底色 +
            #   粗体，比按钮显眼得多，一排看过去很花。
            if getattr(p, "is_apple", False):
                self.title_label.setStyleSheet(
                    f"QLabel#panelTitle{{background:transparent;color:{p.text};"
                    "font-size:10pt;font-weight:600;"
                    "border:none;padding:0px;}"
                )
            else:
                self.title_label.setStyleSheet(
                    "QLabel#panelTitle{background:transparent;color:#000000;"
                    "font-family:SimSun;font-size:9pt;font-weight:normal;"
                    "border:none;padding:0px;}"
                )
            return
        if getattr(p, "is_apple", False):
            self.title_label.setStyleSheet(
                "QFrame#panelTitle, QLabel#panelTitle{"
                f"background-color:transparent;color:{p.text};"
                "font-weight:600;padding:3px 2px;border:none;}"
            )
            return
        self.title_label.setStyleSheet(
            f"QFrame#panelTitle, QLabel#panelTitle{{"
            f"background-color:{p.primary_light};color:{p.primary_dark};"
            f"font-weight:600;padding:3px 6px;border:1px solid {p.border};}}"
        )


#: 滚动条 ◀▶ 小三角的 PNG 路径缓存（``"left" / "right"`` -> 绝对路径）
_ARROW_PNG: dict[str, str] = {}


def scroll_arrow_png(pointing_left: bool) -> str:
    """画出滚动条两端的 ◀ / ▶ 小三角并落盘，返回 QSS ``image:url()`` 能吃的路径。

    ★ 为什么非要落盘：``QScrollBar::left-arrow`` / ``::right-arrow`` 这两个子控件
    只能靠 ``image:url()`` 画出图形 —— Qt 的样式表**不支持**用 border 拼三角形，
    也不支持内联 data URI。不给图，它们就只剩 ``background`` 涂出来的一块纯色
    （1.5.5 实测：16px 青绿条两端是两块空白实心块，看着像"没有箭头"）。

    尺寸取 11x14 = add-line/sub-line 去掉 1px 边框后的内容区，正好不被拉伸。
    采样自原版最大化截图（x1199..1215 / y494..509，条高 16）：原版画的**不是**
    实心三角，而是一个 2px 粗的 `‹` / `›` 折线（宽 5 高 9），色 #4FABA8
    （压在青绿渐变上，比条边 #4FD8B6 略深）。这里用 drawPolyline 复刻，
    并关掉抗锯齿 —— 原版是点阵直边，开了反而发虚。
    画失败就返回空串，调用方退化成无箭头 —— 不能因为画不出箭头就让面板建不起来。
    """
    key = "left" if pointing_left else "right"
    cached = _ARROW_PNG.get(key)
    if cached and os.path.exists(cached):
        return cached
    try:
        from PySide6.QtCore import QPoint
        from PySide6.QtGui import QImage, QPainter, QPen, QPolygon

        from ..store.config import data_dir

        folder = os.path.join(data_dir(), "qss")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"scroll-arrow-{key}.png")
        img = QImage(11, 14, QImage.Format_ARGB32)
        img.fill(0)
        painter = QPainter(img)
        painter.setRenderHint(QPainter.Antialiasing, False)
        pen = QPen(QColor(0x4F, 0xAB, 0xA8))
        pen.setWidth(2)
        painter.setPen(pen)
        if pointing_left:
            pts = QPolygon([QPoint(7, 3), QPoint(3, 7), QPoint(7, 11)])
        else:
            pts = QPolygon([QPoint(4, 3), QPoint(8, 7), QPoint(4, 11)])
        painter.drawPolyline(pts)
        painter.end()
        img.save(path, "PNG")
    except Exception:  # noqa: BLE001 - 见 docstring 最后一句
        return ""
    _ARROW_PNG[key] = path
    return path


def _arrow_qss() -> str:
    """拼出 ◀▶ 两条 QSS 规则；两张图都没生成出来就返回空串。"""
    left = scroll_arrow_png(True).replace("\\", "/")
    right = scroll_arrow_png(False).replace("\\", "/")
    if not (left and right):
        return ""
    return (
        f"QScrollBar::left-arrow:horizontal{{image:url('{left}');}}"
        f"QScrollBar::right-arrow:horizontal{{image:url('{right}');}}"
    )


def _pending_size(path: str) -> str:
    """待发路径的人性化大小；目录给"文件夹"。"""
    try:
        if os.path.isdir(path):
            return "文件夹"
        return _human_size(os.path.getsize(path))
    except OSError:
        return ""


def _pending_size_value(path: str) -> str:
    """待发文件的纯大小（目录不算 —— 类型列已经写明"文件夹"）。"""
    try:
        return _human_size(os.path.getsize(path))
    except OSError:
        return ""


def _now() -> float:
    import time

    return time.time()


def _recv_time(stamp) -> str:
    """「时间」列的显示格式（§2.64）。``0`` / ``None`` 一律给空串。"""
    import time

    try:
        value = float(stamp or 0)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(value))
