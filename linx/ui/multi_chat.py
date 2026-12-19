"""多人对话（群发）窗 —— 原版「与多人对话中---(在线人数: N)」（§2.143）。

★★ **这一颗和「群聊」是两件事，原版只有前者。**

  * **多人对话（本模块）**：把同一句话 / 同一批文件**分别私聊**发给选中的
    N 个人。谁回复都进**各自的单聊窗**（原版就是这么做的，没有服务器）。
  * **群聊（``group_chat.py``）**：一条消息进**同一个会话**，走组播 +
    Blowfish 私信封套，是复写版自己加的"真群"（原版没有）。

1.9.4 及以前，底排第 2 颗「与多人对话」直接开群聊窗 —— 用户 2026-11-20 实测后
明确要求改回来：

    > 点击主界面的多人对话应该弹出原版的这种和多人对话的框，也就是群发消息
    > 或者文件…… 而不是像现在这样弹出一个空群聊的界面。

窗口逐像素照用户给的原版截图（**525×431**，§2.143 量法）+ 最大化截图
（**1364×723**，§2.148 量法）：

::

    ┌ 与多人对话中---(在线人数: 2) ─────────────────────[─][□][×]┐
    │ ┌用户名─┬主机──┬登录名┬组名─┬自定义组名─┬IP地址─┐ │ 发送资料(按Ctrl,Shift键多选) │
    │ │PC     │DESK…│PC    │PC   │           │172.19…│ │ 在线人数: 2                 │
    │ │虚拟w10│DESK…│haha  │     │           │172.24…│ │ 发送文件: 0                 │
    │ │       │     │      │     │           │       │ │ 发送人数: 0                 │
    │ └───────┴─────┴──────┴─────┴───────────┴───────┘ │ ┌─────────────────────────┐ │
    │ ◄────────── 横向滚动条（12px，两端无箭头）────────► │ │   已选文件（大图标）     │ │
    │ A 😊 🖼 📷 ✏ ⏱ 📋                     🔓（右侧锁）│ │ └─────────────────────────┘ │
    │ ┌ 输入框（白底，多行）──────────┐ │ 发送文件 [监视][目录][文件][取消]│
    │ └───────────────────────────────┘ │ 名称 │类型│大小│路径       │
    │                      [关闭(C)][发送(S)▾]│                          │
    └──────────────────────────────────────────────────────────────┘

六条容易做错的：

1. **表格是"整行多选"**（Ctrl / Shift），不是勾选框 —— 原版截图里没有勾选列，
   计数「发送人数」跟着**选中行数**走。
2. **表头 15px、行高 17px**：这两个值必须 `setMinimumSectionSize(1)` 之后才
   压得住（Qt 默认按字体算最小值，17 会被顶到 20+，整张表就比原版高一头）。
   表头 QSS 的 `padding` 要压到 3px。
3. **★ 六列定宽 + 常显横向滚动条，最后一列**不**设 `Stretch`**（§2.148）。
   原版最大化截图里六列只占到 x=702，右边 703..1186 是空白，滚动条却一直在
   —— 说明它就是"定宽列 + 滚动条"，不是"末列撑满"。别再套 §2.139 那条
   "末列只设 Stretch"（那条是给共享窗那种**要**撑满的表用的）。
4. **★ 自己也要列进去，而且能选中**：原版第一行就是本机（``PC /
   DESKTOP-… / PC / PC / 172.19.112.1``），且「在线人数」把自己算一个。
   只列对端时用户看不到自己 ⇒ "看不见自己"（§2.148）；本机行点不动
   ⇒ 用户 2026-11-22 ``多人对话要允许选中自己``（1.9.37 改的）。所以本机行
   **可选中**（``Ctrl+A`` 也含它），但**发送时跳过** —— 本机不是 ``Peer``，
   ``engine.send_text`` 对它只回一条"对方不在线"的失败消息，见
   :meth:`_selected_ips` 与 :meth:`_self_selected` 的说明。
5. **★ 标题不许带应用名**：Windows 平台插件会把 ``applicationDisplayName``
   自动追加成 ``"  - 邻讯"``（``QWindowsWindow::formatWindowTitle``），
   原版标题里没有这一段，且窗口窄时会被截断 ⇒ 见 :meth:`_sync_native_title`。
6. **★ 工具栏照搬普通聊天窗**（``chat_window._build_edit_bar`` 那套：单色
   ``icons.icon(name, palette.text)`` 17px、22×22、``objectName='editIcon'``）。
   1.8.10 试过原版那种 18px 彩色图元，用户直接问"这几个按钮是来搞笑的吗"；
   原版 12 颗里的字号下拉/拼图/刷新我们也没有对应能力，硬拼只会多出自创按钮
   —— 用户上一版就是这么被骂"都是些什么玩意"的。
"""

from __future__ import annotations

import logging
import os
from typing import Callable, Iterable, Optional

from PySide6.QtCore import QEvent, QItemSelectionModel, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFontMetrics, QIcon, QImage, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QColorDialog,
    QDialog,
    QFileDialog,
    QFontDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..core import engine as engine_mod
from . import icons as icons_mod
from . import widgets as ui_widgets
from . import wintitle
from .chat_window import ChatInput
from .history_viewer import HistoryViewer
from .share_window import ShareTable
from .theme import Palette, get_palette
from .widgets import EmoticonPicker, paths_from_mime
from ..i18n import tr, TrTable

log = logging.getLogger(__name__)


# ======================================================================
# 常量（尺寸一律照原版截图量，注释里写清出处）
# ======================================================================

#: 窗口总尺寸。原版截图 525×431（标题栏 30 + 客户区 401）。
_WINDOW_SIZE = (525, 431)

#: 最小可拖到的大小。原版是**标准可缩放窗口**（WS_THICKFRAME + 最大化按钮），
#: 4 颗右栏按钮 + 六列表格挤不出更小的了，再小就切字。
_MIN_WINDOW_SIZE = (508, 330)

#: 右栏（发送资料）宽 177 —— 原版最大化截图量法：竖直分隔线在 x=1187，
#: 窗口右边缘 1364，右侧只剩 2px 边框 ⇒ 1188..1362 = 175，取 177（含边框）。
_RIGHT_WIDTH = 177

#: 用户表六列 —— 原版表头就是这六个词，逐字照抄（别把「主机」写成"机器名"、
#: 别把「自定义组名」写成"备注"）。
_COLUMNS = TrTable((tr("用户名"), tr("主机"), tr("登录名"), tr("组名"), tr("自定义组名"), tr("IP地址")))

#: 六列定宽。原版每行 x=702 处有竖线、其后 703..1186 空白，据此反推列边界
#: ``2 / 102 / 202 / 302 / 452 / 602 / 702`` ⇒ 宽 ``100/100/100/150/150/100``。
#: 合计 700px：默认 525 宽的窗里装不下 ⇒ 横向滚动条必然出现（原版也是）。
_COLUMN_WIDTHS = (100, 100, 100, 150, 150, 100)

#: 表格横向滚动条的高度（原版实测 ~12px，亮色底 ``#E8F5F1``、**两端没有箭头**）。
_SCROLLBAR_HEIGHT = 12

#: 行高 17px —— 原版截图里每一行分隔线间隔实测 17px（y48/65/82/99…）。
_ROW_HEIGHT = 17

#: 大图标模式的行高（「显示大图标」菜单项）。
_ROW_HEIGHT_LARGE = 30

#: 表头高 15px（原版 y33..47）。
_HEADER_HEIGHT = 15

#: 输入框高 71px（原版 y332..402）。
_INPUT_HEIGHT = 71

#: 底部按钮条高 24px（原版 y405..428）。
_FOOT_HEIGHT = 24

#: 输入框上方那排图标的高度（原版 y598..628 ⇒ 31）。
_TOOLS_HEIGHT = 31

#: 标题（原版："与多人对话中---(在线人数: 2)"，三个连字符）。
_TITLE_FORMAT = "与多人对话中---(在线人数: {count})"
_TITLE_BASE = "与多人对话中"

#: 右键用户表的菜单 —— **原版 13 项，逐字照抄**（§2.143 用户截图 2）。
MULTI_MENU_ENTRIES = TrTable((
    tr("全选"),
    tr("全不选"),
    tr("反选"),
    tr("锁定当前选择的用户"),
    tr("解除锁定选择的用户"),
    tr("当前锁定选择的用户置前"),
    tr("取消锁定选择的用户置前"),
    tr("显示大图标"),
    tr("显示小图标"),
    tr("文件下载监视"),
    tr("查看全部聊天记录"),
    tr("搜索"),
    tr("刷新"),
))

#: 分隔线插在**这些索引之前**（原版截图：反选后、解除锁定后、取消置前后、
#: 显示小图标后、搜索后各一条，共 5 条）。
MULTI_MENU_SEPARATOR_BEFORE = (3, 5, 7, 9, 12)


def _skin_of(app) -> str:
    """从配置里取皮肤名（``LinxApp`` 不持有 theme，皮肤只有设置里那份）。"""
    return str(getattr(getattr(app, "settings", None), "skin", "") or "apple_light")


def _human_size(size: int) -> str:
    """把字节数写成 ``1.2 MB`` 这种样子（右栏明细表用）。"""
    value = float(max(0, int(size)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def _file_kind(path: str) -> str:
    """明细表「类型」列：目录写"文件夹"，文件写"XXX 文件"。"""
    if os.path.isdir(path):
        return "文件夹"
    ext = os.path.splitext(path)[1].lstrip(".").upper()
    return tr('{0} 文件').format(ext) if ext else tr("文件")


def _ip_rank(ip: str) -> tuple:
    """挑"我这台机器"的地址时的优先级 —— **复用引擎那一份**（§2.215）。

    以前这里有一份独立实现，而主界面 ``self_peer()`` 又是第三套规则，
    挑出来的 IP 可能不同 ⇒ 发给自己时消息落进另一个会话，用户看到"没收到"。
    """
    return engine_mod.ip_rank(ip)


def build_multi_menu(
    parent,
    *,
    has_selection: bool = True,
    locked: bool = False,
    pinned: bool = False,
    large_icons: bool = False,
    watch_downloads: bool = False,
    on_action: Optional[Callable[[int], None]] = None,
) -> QMenu:
    """生成「与多人对话」窗里右键用户表的菜单（原版 13 项 + 5 条分隔线）。

    抽成**模块级函数**是为了能被测试直接比较项名与顺序 —— 菜单本身就是
    "和原版一不一样"的判据（和 ``build_group_node_menu`` /
    ``ChatWindow.IMAGE_MENU_ENTRIES`` 同一套路）。

    :param has_selection: 有没有选中行。没有就把"锁定/置前"那一组置灰 ——
                         原版在空选择上点它们也没有任何反应。
    :param on_action: 回调，参数是**在** :data:`MULTI_MENU_ENTRIES` **里的索引**。
    """
    menu = QMenu(parent)
    for index, text in enumerate(MULTI_MENU_ENTRIES):
        if index in MULTI_MENU_SEPARATOR_BEFORE:
            menu.addSeparator()
        action = menu.addAction(text)

        # 锁定 / 置前 这四项：没有选中行就没有意义
        if index in (3, 4, 5, 6):
            action.setEnabled(bool(has_selection))

        # 三个"当前状态"型条目要显示勾选 / 可用态
        if index == 3:            # 锁定当前选择的用户
            action.setCheckable(True)
            action.setChecked(bool(locked))
        elif index == 5:          # 当前锁定选择的用户置前
            action.setCheckable(True)
            action.setChecked(bool(pinned))
        elif index == 7:          # 显示大图标
            action.setCheckable(True)
            action.setChecked(bool(large_icons))
        elif index == 8:          # 显示小图标
            action.setCheckable(True)
            action.setChecked(not large_icons)
        elif index == 9:          # 文件下载监视
            action.setCheckable(True)
            action.setChecked(bool(watch_downloads))

        # ★ 默认参数坑：``lambda _=False: on_action(index)`` 里 ``index`` 是
        #   循环变量，不绑会全部指向最后一个值（13 项全变"刷新"）。
        action.triggered.connect(
            lambda _checked=False, i=index: (on_action(i) if on_action else None)
        )
    return menu


class MultiTable(ShareTable):
    """用户表 —— 复用共享窗那套**自绘网格线**（§2.137）。

    为什么是继承而不是 ``setShowGrid(True)``：皮肤 QSS 会给每个 item 铺底色，
    Qt 自己画的网格线会被整片盖掉（实测 ``showGrid()`` 返回 True、
    ``gridlineColor`` 也对，取样像素却恒等于底色 ⇒ 用户看到的就是"没有格子"）。
    原版这张表**有格子**，而且空白区也一路画到底（截图里 2 行数据、格子却铺满
    到 y=283）。

    ★ 与共享窗唯一的差别：**横线到末列右边就停**（§2.148）。原版六列只占
    x=2..702，其右 703..1186 是一片**没有格子**的空白（最大化截图实测）；
    共享窗那张表是末列撑满，所以那边照旧铺到视口边。
    """

    def _grid_width(self, fallback: int) -> int:
        last = self.columnCount() - 1
        if last < 0 or self.isColumnHidden(last):
            return fallback
        edge = self.columnViewportPosition(last) + self.columnWidth(last)
        return max(0, min(fallback, edge))


class MultiChatWindow(QDialog):
    """「与多人对话中---(在线人数: N)」窗 —— 群发，不是群聊。"""

    #: 关窗时发出来。MainWindow 用它摘引用（留着引用再 ``show()`` 会崩，§2.74）。
    closed = Signal()

    def __init__(self, app, palette: Optional[Palette] = None):
        # ★ 不给 parent（§2.74）：被拥有的窗口在 Windows 上永远压在属主上面，
        #   点主窗只会看到标题栏闪一下。回收由 MainWindow 管。
        super().__init__(None)
        self.app = app
        self.palette = palette or get_palette(_skin_of(app))

        self.setWindowTitle(_TITLE_BASE)
        self.resize(*_WINDOW_SIZE)
        self.setMinimumSize(*_MIN_WINDOW_SIZE)
        # 原版是标准窗口（标题栏有最小化 / 最大化 / 关闭三颗系统按钮，边框
        # 可拖大小）。QDialog 默认只带关闭按钮，也不是**标准窗口帧** ⇒ 用户的
        # 抱怨是"标题栏显示不全、没法拖动大小"，所以要显式换成 Qt.Window 类型
        # 并把四个按钮提示都给齐（§2.148，实测原生风格里 WS_THICKFRAME /
        # WS_MAXIMIZEBOX / WS_MINIMIZEBOX 全为 True）。
        self.setWindowFlags(
            Qt.Window
            | Qt.WindowTitleHint
            | Qt.WindowSystemMenuHint
            | Qt.WindowMinimizeButtonHint
            | Qt.WindowMaximizeButtonHint
            | Qt.WindowCloseButtonHint
        )
        # 原版右下角**没有**那块斜纹拖拽点（标准边框已经能拖），别多画一个。
        self.setSizeGripEnabled(False)
        self.setModal(False)
        self.setAcceptDrops(True)

        #: 右栏「发送资料」里待发的文件/目录（绝对路径，去重）
        self._files: list[str] = []
        #: 待发送的图片（截图 / 粘贴 / 「发送图片」共用；点「发送」才发）
        self._pending_images: list[str] = []
        #: 被锁定的用户 IP（原版 `Peer.locked` 的界面侧副本，刷新后要保住）
        self._locked: set[str] = set()
        #: 被置顶的用户 IP（「…置前」菜单项）
        self._pinned: set[str] = set()
        #: 当前行序对应的 Peer 列表 —— 行号 → Peer 的唯一映射（别再去表里翻）。
        #: ★ 第 0 行是**本机**，对应 ``None``（本机不是 Peer，也不该被发到）。
        self._peers: list = []
        #: 「显示大图标」
        self._large_icons = False
        #: 「文件下载监视」
        self._watch_downloads = False
        #: 「发送文件监视」按钮（和上面那个互斥：同一张表只能显示一个方向）
        self._watch_send = False
        #: 「搜索」筛出来的关键字（空 = 不过滤）
        self._filter = ""

        root = QHBoxLayout(self)
        # 原版客户区 x4..518 / y31..430；左右上下留白就是下面这几个数。
        root.setContentsMargins(4, 2, 2, 2)
        root.setSpacing(0)
        root.addWidget(self._build_left(), 1)
        root.addWidget(self._build_right())

        # 底部那行临时提示的自动清空定时器（原版没有状态行，所以只在
        # 需要时占用底条左侧那片空白，不额外加控件行）。
        self._hint_timer = QTimer(self)
        self._hint_timer.setSingleShot(True)
        self._hint_timer.timeout.connect(lambda: self.hint.setText(""))

        # ★ 1.9.38（§2.188）：消息区 / 输入框上的文件拖放要进「发送资料」队列
        self._watch_inner_drops()

        self.reload()

    # ==================================================================
    # 建界面
    # ==================================================================

    def _build_left(self) -> QWidget:
        """左栏：用户表 → 图标行 → 输入框 → 底部按钮条（原版四段结构）。"""
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)

        self.table = MultiTable(0, len(_COLUMNS))
        self.table.setHorizontalHeaderLabels(list(_COLUMNS))
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        # ★ 整行多选（Ctrl / Shift）—— 原版没有勾选列，"发送人数"就是选中行数。
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(False)
        self.table.setWordWrap(False)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        # ★★ 横向滚动条**常显**（§2.148）：原版最大化截图里六列只到 x=702、
        #    右边一片空白，可底部那条 12px 亮色滚动条照样在。用 AsNeeded 的话
        #    窗口一拉宽就消失，用户就是拿"底部没有滚动条"来指我们的。
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        #    亮色细条 + 两端无箭头，逐像素照原版（#E8F5F1 底、#8BBB7A 滑块）。
        if getattr(self.palette, "is_apple", False):
            self.table.horizontalScrollBar().setStyleSheet(
                "QScrollBar:horizontal { background: transparent; height: 8px;"
                " margin: 1px 2px; border: none; }"
                f"QScrollBar::handle:horizontal {{ background: {self.palette.border};"
                " border-radius: 3px; min-width: 24px; }"
                "QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {"
                " width: 0; height: 0; border: 0; background: transparent; }"
                "QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {"
                " background: transparent; }"
            )
        else:
            self.table.horizontalScrollBar().setStyleSheet(
                "QScrollBar:horizontal {"
                f" height: {_SCROLLBAR_HEIGHT}px; background: #E8F5F1;"
                " border: 0; border-top: 1px solid #C8DCD4; margin: 0; }"
                "QScrollBar::handle:horizontal { background: #8BBB7A;"
                " border-radius: 0; min-width: 24px; }"
                "QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {"
                " width: 0; border: 0; background: transparent; }"
                "QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {"
                " background: transparent; }"
            )

        vheader = self.table.verticalHeader()
        vheader.setVisible(False)
        # ★ 先放开最小行高限制，17px 才压得住（Qt 默认按字体算，会把 17 顶上去）。
        vheader.setMinimumSectionSize(1)
        vheader.setDefaultSectionSize(_ROW_HEIGHT)

        header = self.table.horizontalHeader()
        header.setMinimumSectionSize(1)
        # ★ 表头 QSS 的 padding 必须**先**改、`setFixedHeight` **后**设：
        #   `setStyleSheet` 会重新 polish 一次，把之前设死的高度顶回去（§2.139）。
        header.setStyleSheet("QHeaderView::section { padding: 1px 3px; }")
        header.setFixedHeight(_HEADER_HEIGHT)
        header.setHighlightSections(False)
        # ★★ 原版是**六列定宽 + 横向滚动条**，所以这里六列全 Interactive，
        #    **不**给末列设 Stretch（§2.148：那会让末列吃掉整片空白，
        #    滚动条随之消失 —— 正好反着来）。
        header.setStretchLastSection(False)
        for index, width in enumerate(_COLUMN_WIDTHS):
            header.setSectionResizeMode(index, QHeaderView.Interactive)
            self.table.setColumnWidth(index, width)

        self.table.itemSelectionChanged.connect(self._update_counts)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_user_menu)
        lay.addWidget(self.table, 1)

        lay.addWidget(self._build_tools())

        # 输入区单独包一层，好铺原版那块浅色底（全局 QSS 的 `#inputPanel`）。
        self.input = ChatInput()
        self.input.setFixedHeight(_INPUT_HEIGHT)
        self.input.sendRequested.connect(self._on_send)
        # ★ 1.9.31（§2.172）：剪贴板粘进来的图 —— 缩略图输入框自己插好了，
        #   这里只登记待发队列（同单聊窗 / 群聊窗）。
        self.input.imagePasted.connect(self._on_image_pasted)
        self.input.filesPasted.connect(self._on_files_pasted)
        panel = QWidget()
        panel.setObjectName("inputPanel")
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(0, 0, 0, 0)
        panel_layout.setSpacing(0)
        panel_layout.addWidget(self.input)
        lay.addWidget(panel)

        lay.addWidget(self._build_foot())
        return box

    def _build_tools(self) -> QWidget:
        """输入框上方那排图标 —— **就是普通聊天窗那排**（§2.148）。

        ★ 用户 2026-11-20 的原话：``这个和普通聊天窗大同小异啊，你怎么这么
        困难实现呢？``；再上一版那排被他骂成 ``都是些什么玩意``——因为 1.9.7
        前面自己"发挥"了三颗（加文件 / 加目录 / 立即发送），原版根本没有。

        ⇒ 直接照搬 ``chat_window._build_edit_bar()`` 的**同一套参数**：
        单色 ``icons.icon(name, palette.text)``、17px 图标、22×22 按钮、
        ``objectName='editIcon'`` 交给全局 QSS 管悬停/按下态，末尾 ``stretch``
        之后是最右那颗锁（回车发送开关）。

        为什么不凑原版那 12 颗：① 原版位图已按版权要求删掉（``tests/
        test_ui_smoke.py`` 钉死 ``assets/orig`` 必须为空）；② 1.8.10 试过用
        ``color_icon()`` 的 18px 彩色图元凑，用户反馈"像一排彩色小点、悬停也
        没反馈"；③ 原版 12 颗里的字号下拉 / 拼图 / 刷新 / 锁定我们压根没有
        对应能力，硬画出来就是又一批"看不懂的按钮"。真要用不着的东西不该占
        位置 —— 加文件/加目录在右栏「文件」「目录」两颗按钮上。
        """
        bar = QWidget()
        bar.setObjectName("multiTools")
        bar.setFixedHeight(_TOOLS_HEIGHT)
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(2)

        self._tool_buttons: list[QToolButton] = []

        def _add(icon_name: str, tip: str, slot) -> QToolButton:
            button = QToolButton()
            button.setObjectName("editIcon")
            button.setAutoRaise(True)
            button.setFixedSize(22, 22)
            button.setIconSize(QSize(17, 17))
            button.setIcon(
                icons_mod.icon(
                    icon_name,
                    getattr(self.palette, "on_chat_tool_c", self.palette.text),
                    hover_color=self.palette.primary,
                )
            )
            button.setToolTip(tip)
            button.clicked.connect(slot)
            lay.addWidget(button)
            self._tool_buttons.append(button)
            return button

        _add("font", tr("设置正文字体与字号"), self._pick_font)
        _add("smiley", tr("插入表情"), self._pick_emoticon)
        # ★ 1.9.32（§2.175）用户：截图图标换成**剪刀**，而且▾是**单独一颗**
        #   小箭头（原版不是从图标里切一块）。三个聊天窗（单聊 / 群聊 / 这里）
        #   形态一致 —— 这扇窗以前连下拉菜单都没有。
        self.shot_btn = _add("scissors", tr("截取屏幕（截完先存着，点「发送」才发）"),
                             self._pick_screenshot)
        lay.removeWidget(self.shot_btn)
        shot_box = QWidget()
        shot_box.setStyleSheet("background: transparent;")
        shot_row = QHBoxLayout(shot_box)
        shot_row.setContentsMargins(0, 0, 0, 0)
        shot_row.setSpacing(0)
        shot_row.addWidget(self.shot_btn)
        self.shot_arrow = QToolButton(shot_box)
        self.shot_arrow.setObjectName("editIconArrow")
        self.shot_arrow.setAutoRaise(True)
        # ★ 1.9.37（§2.183）：10×22 / 图标 10px，见单聊窗同处注释
        self.shot_arrow.setFixedSize(10, 22)
        self.shot_arrow.setIconSize(QSize(10, 10))
        self.shot_arrow.setIcon(icons_mod.icon("caret-down", self.palette.text))
        self.shot_arrow.setToolTip(tr("截图选项：截图时隐藏 / 显示当前窗口"))
        # ★ 不挂 setMenu（§2.177，理由见单聊窗同处）—— Qt 会多画一个系统小三角
        #   并把 14px 图标压到 ~9px。
        self._build_screenshot_menu()
        self.shot_arrow.clicked.connect(self._popup_shot_menu)
        shot_row.addWidget(self.shot_arrow)
        lay.addWidget(shot_box)
        self._tool_buttons.append(self.shot_arrow)   # 按钮本身 _add 已经记过了
        # ★ 1.9.37（§2.182）用户：`多人对话的添加自定义表情按钮要改为发送图片`。
        #   与单聊窗第 4 颗同口径：选图 → 放进输入区**等发送**（选完不自动发）。
        #   「添加自定义表情」没丢：第 2 颗「插入表情」面板里有「表情管理…」，
        #   自定义表情在那里导入（这颗以前是"选图入库当表情"，跟"把这张图
        #   发给选中的人"是两件事）。
        _add("image", tr("发送图片（选好后放进输入区，点「发送」发出去）"),
             self._pick_image)
        _add("pen", tr("设置文字颜色"), self._pick_color)
        _add("clock", tr("查看聊天记录"), self._open_history)
        _add("clip", tr("复制输入框文字"), self._copy_all)

        lay.addStretch(1)

        # 最右那颗锁：回车发送开关（与单聊窗**同位置、同语义**）
        self.lock_btn = QToolButton()
        self.lock_btn.setObjectName("editIcon")
        self.lock_btn.setAutoRaise(True)
        self.lock_btn.setFixedSize(22, 22)
        self.lock_btn.setIconSize(QSize(17, 17))
        self.lock_btn.clicked.connect(self._toggle_send_with_enter)
        lay.addWidget(self.lock_btn)
        self._tool_buttons.append(self.lock_btn)
        self._refresh_lock_button()
        return bar

    def _lock_on(self) -> bool:
        """回车直接发送开着没有（全局设置，单聊窗那颗锁是同一个开关）。"""
        return bool(getattr(getattr(self.app, "settings", None), "send_with_enter", False))

    def _refresh_lock_button(self) -> None:
        """按当前开关刷新最右那颗锁的图标与提示（照抄单聊窗的两种形态）。"""
        if not hasattr(self, "lock_btn"):
            return
        if self._lock_on():
            self.lock_btn.setIcon(
                icons_mod.icon("unlock", "#2e9e4f", hover_color="#1f7a3a")
            )
            self.lock_btn.setToolTip(
                tr("回车发送：已开启（Enter 直接发送，Shift+Enter 换行）。"
                "点击改为：Enter 只换行")
            )
        else:
            self.lock_btn.setIcon(
                icons_mod.icon("lock", "#8a8a8a", hover_color="#5a5a5a")
            )
            self.lock_btn.setToolTip(
                tr("回车发送：已关闭（Enter 只换行，发送用「发送」按钮或 Alt+S）。"
                "点击改为：Enter 直接发送")
            )

    def _toggle_send_with_enter(self) -> None:
        """最右那颗锁：切换「Enter 直接发送」（和单聊窗写的是同一份设置）。"""
        app = self.app
        update = getattr(app, "update_settings", None)
        if update is not None:
            update(send_with_enter=not self._lock_on())
        else:                                  # 测试里的假 app 没有这个口
            setattr(app.settings, "send_with_enter", not self._lock_on())
        self._refresh_lock_button()
        if hasattr(self, "hint"):
            self._show_hint(
                tr("回车现在是直接发送（Shift+Enter 换行）")
                if self._lock_on()
                else tr("回车现在是换行（发送请点「发送」或按 Alt+S）")
            )

    def _build_foot(self) -> QWidget:
        """底部按钮条（原版高 24）：左边空着，右边「关闭(C)」「发送(S)▾」。

        ★★ 1.9.8 修：用户 ``关闭和发送按钮显示不全，还没水平对齐``。两个真因：

        1. 发送那颗原来写成 ``objectName="multiSend"`` —— 皮肤里只有
           ``QPushButton#chatAction, QToolButton#chatAction`` 这一条按钮样式，
           而通用规则 ``QPushButton:flat, QToolButton { border: none; ... }``
           会给**所有** QToolButton 去掉边框 ⇒ 发送那颗渲染成"光文字 + 一个小
           箭头方块"，跟关闭那颗完全不像一对。
        2. 两颗都 ``setFixedHeight(21)`` —— 而 ``#chatAction`` 自己算出来是
           ``min-height 16 + padding 1×2 + border 1×2 = 20``，硬顶到 21 再落进
           22px 的可用高度里就**被底边裁掉**（截图里两颗下边框都缺一条）。

        ⇒ 照抄单聊窗 ``_build_button_bar()``：两颗都用 ``chatAction``、
        **不设固定高**、只给最小宽度（原版实测关闭 50 / 发送 68，间距 11）。
        """
        foot = QFrame()
        foot.setObjectName("chatFoot")
        foot.setFixedHeight(_FOOT_HEIGHT)
        lay = QHBoxLayout(foot)
        lay.setContentsMargins(6, 2, 2, 2)
        lay.setSpacing(11)

        #: 临时提示（原版这里没有状态行，所以平时是空的，只在必要时借用这片
        #: 空白 —— 新增一整行会把 525×431 的布局顶歪）。
        self.hint = QLabel("")
        self.hint.setObjectName("multiHint")
        lay.addWidget(self.hint, 1)

        self.close_btn = QPushButton(tr("关闭(&C)"))
        self.close_btn.setObjectName("chatAction")
        self.close_btn.setMinimumWidth(50)        # §2.62 原版实测 50px
        self.close_btn.setToolTip(tr("关闭这个窗口"))
        self.close_btn.clicked.connect(self.close)
        lay.addWidget(self.close_btn)

        # 「发送(S)▾」：主体发送，旁边那个小箭头拉出"发送并关闭窗口"。
        # 用 QToolButton 是因为只有它有 MenuButtonPopup（QPushButton 没有）。
        self.send_btn = QToolButton()
        self.send_btn.setObjectName("chatAction")
        self.send_btn.setText(tr("发送(&S)"))
        self.send_btn.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.send_btn.setMinimumWidth(68)         # §2.62 原版实测 68px（含箭头）
        self.send_btn.setPopupMode(QToolButton.MenuButtonPopup)
        menu = QMenu(self.send_btn)
        close_action = menu.addAction(tr("发送并关闭窗口"))
        close_action.triggered.connect(self._on_send_and_close)
        self.send_btn.setMenu(menu)
        # ★ 别用 setDefaultAction：带 action 的 QToolButton 会按 action 的图标/
        #   文字重算 sizeHint，宽度和关闭那颗对不齐。直接连 clicked（单聊窗同款）。
        self.send_btn.clicked.connect(self._on_send)
        lay.addWidget(self.send_btn)

        # ★ 强制两颗**等高等顶**（用户："还没水平对齐"）。实测 offscreen 下
        #   QPushButton 自算 20px、QToolButton 自算 19px —— 差这 1px 就是"没对齐"。
        #   取两者 sizeHint 的大者，再夹到"底条高度 - 上下留白"以内（超了就会被
        #   底边裁掉，上一版硬写 21px 就是这么缺的边框）。
        for button in (self.close_btn, self.send_btn):
            button.ensurePolished()
        same_height = max(
            self.close_btn.sizeHint().height(), self.send_btn.sizeHint().height()
        )
        same_height = max(16, min(same_height, _FOOT_HEIGHT - 4))
        for button in (self.close_btn, self.send_btn):
            button.setFixedHeight(same_height)
        return foot

    def _build_right(self) -> QWidget:
        """右栏「发送资料」：三行计数 → 已选文件图标区 → 四个按钮 → 明细表。"""
        panel = QWidget()
        panel.setObjectName("multiRight")
        panel.setFixedWidth(_RIGHT_WIDTH)
        lay = QVBoxLayout(panel)
        # 左边留 4px：表格的末列（组名）在 525 宽时本来就会被切在一个字中间，
        # 右栏文字再贴着分隔线，看起来就是"友在线人数: 1"黏成一串（实测截图确认）。
        # 4px 是唯一能兼顾"不黏"与"仍有 171px 放 1 标签 + 4 按钮"的值。
        lay.setContentsMargins(4, 4, 2, 2)
        lay.setSpacing(0)

        tip = QLabel(tr("发送资料(按Ctrl,Shift键多选)"))
        tip.setObjectName("multiTip")
        lay.addWidget(tip)

        self.online_label = QLabel(tr("在线人数: 0"))
        self.file_count_label = QLabel(tr("发送文件: 0"))
        self.people_label = QLabel(tr("发送人数: 0"))
        for label in (self.online_label, self.file_count_label, self.people_label):
            label.setObjectName("multiCount")
            lay.addWidget(label)

        lay.addSpacing(4)

        # 已选文件的**大图标视图**（原版上面那块空面板就是它；没文件时是空白）
        self.file_icons = QListWidget()
        self.file_icons.setViewMode(QListWidget.IconMode)
        self.file_icons.setResizeMode(QListWidget.Adjust)
        self.file_icons.setMovement(QListWidget.Static)
        self.file_icons.setIconSize(QSize(32, 32))
        self.file_icons.setGridSize(QSize(56, 52))
        self.file_icons.setWordWrap(True)
        self.file_icons.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.file_icons.setToolTip(tr("把文件或文件夹拖到这里"))
        self.file_icons.setAcceptDrops(True)
        self.file_icons.installEventFilter(self)
        lay.addWidget(self.file_icons, 1)

        row = QHBoxLayout()
        row.setSpacing(2)
        row.setContentsMargins(0, 2, 0, 2)

        # ★ 宽度一律按**真实字宽**算，别照抄像素（§2.148）：
        #   9pt「发送文件」墨迹 48px、两个汉字的按钮 24px。右栏 177px 减去
        #   左右留白只剩 173，硬塞 4 颗 30px 的按钮 + 48px 标签就是 176 ⇒
        #   Qt 会把最后那颗「取消」挤出右栏（或者把标签压成"发…件"）。
        metrics = QFontMetrics(self.font())

        # ★★ 原版这一行是 **1 个纯文字标签 + 4 颗带边框按钮**（§2.148，4 倍
        #    放大截图确认：`发送文件` 没有边框、`监视`/`目录`/`文件`/`取消`
        #    都有灰边框）。上一版把它们错并成一颗「发送文件监视」按钮，用户
        #    原话：``右边的发送文件是个标签，监视是个按钮，你做成了个啥``。
        self.send_file_label = QLabel(tr("发送文件"))
        self.send_file_label.setObjectName("multiSendFileLabel")
        self.send_file_label.setFixedWidth(metrics.horizontalAdvance("发送文件") + 2)
        row.addWidget(self.send_file_label)

        # 「监视」= 下面那张表改看**发出方向**的传输进度（可观测量，非装饰）。
        self.watch_btn = QPushButton(tr("监视"))
        self.watch_btn.setCheckable(True)
        self.watch_btn.setToolTip(tr("勾上之后下面显示正在发出的文件进度"))
        self.watch_btn.toggled.connect(self._on_watch_send)
        row.addWidget(self.watch_btn)

        self.directory_btn = QPushButton(tr("目录"))
        self.directory_btn.clicked.connect(self._pick_folder)
        row.addWidget(self.directory_btn)

        self.file_btn = QPushButton(tr("文件"))
        self.file_btn.clicked.connect(self._pick_files)
        row.addWidget(self.file_btn)

        self.cancel_btn = QPushButton(tr("取消"))
        self.cancel_btn.setToolTip(tr("清空右边这批待发资料"))
        self.cancel_btn.clicked.connect(self.clear_files)
        row.addWidget(self.cancel_btn)
        # ★ 顺序：先压 padding 再定宽/定高（`setStyleSheet` 会重新 polish，§2.139）
        for button in (self.watch_btn, self.directory_btn, self.file_btn, self.cancel_btn):
            button.setStyleSheet("padding: 0px 1px;")
        # 内容宽 = 字宽 24 + 左右 padding 2 + 边框 2 = 28（留 0 余量刚好不切）
        for button in (self.watch_btn, self.directory_btn, self.file_btn, self.cancel_btn):
            button.setFixedWidth(metrics.horizontalAdvance(button.text()) + 4)
            button.setFixedHeight(20)
        lay.addLayout(row)

        self.file_table = QTableWidget(0, 4)
        self.file_table.setHorizontalHeaderLabels(["名称", "类型", "大小", "路径"])
        self.file_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.file_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.file_table.setWordWrap(False)
        self.file_table.verticalHeader().setVisible(False)
        self.file_table.verticalHeader().setMinimumSectionSize(1)
        self.file_table.verticalHeader().setDefaultSectionSize(16)
        file_header = self.file_table.horizontalHeader()
        file_header.setMinimumSectionSize(1)
        file_header.setStyleSheet("QHeaderView::section { padding: 1px 2px; }")
        file_header.setFixedHeight(16)
        file_header.setStretchLastSection(False)
        for index, width in enumerate((44, 40, 40)):
            file_header.setSectionResizeMode(index, QHeaderView.Interactive)
            self.file_table.setColumnWidth(index, width)
        file_header.setSectionResizeMode(3, QHeaderView.Stretch)
        self.file_table.setFixedHeight(120)
        lay.addWidget(self.file_table)
        return panel

    # ==================================================================
    # 数据刷新
    # ==================================================================

    def _self_row(self) -> tuple:
        """本机那一行的六个格子（原版第一行就是自己，§2.148）。

        用户原话：``看不见自己`` —— 原版把本机也列进这张表（``PC / DESKTOP-…
        / PC / PC / 172.19.112.1``），我们的 ``online_peers()`` 只有对端，
        所以自己那行得从**设置 + 服务**拼出来：

        * 用户名 / 登录名 / 组名 ← ``settings.display_name`` /
          ``settings.login_name`` / ``settings.group``；
        * 主机 ← ``service.host_name``（就是广播里发的那个，与本机对端看到的
          一致），拿不到才退回 ``socket.gethostname()``；
        * 自定义组名 ← 空（``local_groups`` 是"我给**别人**起的分组名"，
          自己不需要）；
        * IP地址 ← ``service._local_ips`` 里最像"我这台机器"的那个（见
          :func:`_ip_rank`：真实内网段优先，APIPA 垫底），全没有才退回
          ``127.0.0.1``。
        """
        settings = getattr(self.app, "settings", None)
        engine = getattr(self.app, "engine", None)
        service = getattr(engine, "service", None)

        host = str(getattr(service, "host_name", "") or "")
        if not host:
            try:
                import socket

                host = socket.gethostname()
            except Exception:                              # noqa: BLE001
                host = ""

        # ★ 1.9.61（§2.215）：与"自己"聊天窗用**同一个** IP（会话 key 必须一致）
        ip = ""
        if engine is not None and hasattr(engine, "self_ip"):
            ip = engine.self_ip()
        if not ip:
            candidates = [i for i in (getattr(service, "_local_ips", None) or ()) if i]
            ip = min(candidates, key=_ip_rank) if candidates else "127.0.0.1"

        return (
            str(getattr(settings, "display_name", "") or ""),
            host,
            str(getattr(settings, "login_name", "") or ""),
            str(getattr(settings, "group", "") or ""),
            "",
            ip,
        )

    def reload(self, *, keep_selection: bool = True) -> None:
        """重新拉一次在线用户，并同步标题 / 三个计数。

        排序：**自己恒在第 1 行 → 置前的 → 锁定的 → 按显示名**。
        原版「置前」就是干这个的。
        """
        engine = getattr(self.app, "engine", None)
        peers = list(engine.online_peers()) if engine is not None else []

        if self._filter:
            keyword = self._filter.lower()
            peers = [
                p for p in peers
                if keyword in (p.display_name or "").lower()
                or keyword in (p.host or "").lower()
                or keyword in (p.login_name or "").lower()
                or keyword in (p.group or "").lower()
                or keyword in (p.ip or "").lower()
            ]

        peers.sort(
            key=lambda p: (
                0 if p.ip in self._pinned else 1,
                0 if (p.ip in self._locked or getattr(p, "locked", False)) else 1,
                (p.display_name or "").lower(),
            )
        )
        previous = set(self._selected_ips()) if keep_selection else set()
        # ★ 第 0 行是本机 —— 用 ``None`` 占位，_selected_ips() 会跳过它，
        #   所以"全选"永远不会把消息发给自己。
        self._peers = [None] + peers

        self.table.setRowCount(0)
        for row, peer in enumerate(self._peers):
            self.table.insertRow(row)
            self.table.setRowHeight(row, _ROW_HEIGHT_LARGE if self._large_icons else _ROW_HEIGHT)
            if peer is None:
                values = self._self_row()
            else:
                values = (
                    peer.display_name,
                    peer.host,
                    peer.login_name,
                    peer.group,
                    self._custom_group(peer.ip),
                    peer.ip,
                )
            for column, text in enumerate(values):
                item = QTableWidgetItem(text or "")
                item.setData(Qt.UserRole, "" if peer is None else peer.ip)
                item.setToolTip(text or "")
                if peer is None:
                    # ★ 1.9.37（§2.181）用户：`多人对话要允许选中自己`。
                    #   以前这里只有 `ItemIsEnabled` ⇒ 本机行**点不动**（既不
                    #   高亮也不进选中集），看着就像表坏了。现在可选中，
                    #   但发送时跳过 —— 本机不是 Peer，见 `_selected_ips()`。
                    item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                elif peer.ip in self._locked or getattr(peer, "locked", False):
                    font = item.font()
                    font.setBold(True)
                    item.setFont(font)
                self.table.setItem(row, column, item)
            if self._large_icons:
                self._apply_row_icon(row)
        self.table.clearSelection()
        if previous:
            self._select_ips(previous)

        # ★ 「在线人数」把自己也算一个（原版 2 行数据 → 在线人数: 2）。
        self._update_title(len(self._peers))
        self._update_counts()

    def _custom_group(self, ip: str) -> str:
        """「自定义组名」列 —— 用户自己给这个 IP 起的分组名（没有就是空）。"""
        settings = getattr(self.app, "settings", None)
        mapping = getattr(settings, "local_groups", None) or {}
        try:
            return str(mapping.get(ip, "") or "")
        except Exception:                                  # noqa: BLE001
            return ""

    def _update_title(self, online: int) -> None:
        """窗口标题 / 「在线人数」都跟着在线数走（原版标题里就带着它）。"""
        text = _TITLE_FORMAT.format(count=online)
        self.setWindowTitle(text if online else _TITLE_BASE)
        self._sync_native_title()
        self.online_label.setText(tr('在线人数: {0}').format(online))

    def _sync_native_title(self) -> None:
        """把 Windows 原生标题里 Qt 自动追加的 ``" - 邻讯"`` 去掉（§2.148）。

        实测（``tools/_probe_frame.py``，``QT_QPA_PLATFORM=windows``）：:

            Qt windowTitle()      = '与多人对话中---(在线人数: 2)'
            原生 GetWindowTextW() = '与多人对话中---(在线人数: 2) - 邻讯'

        来源是 Windows 平台插件的 ``QWindowsWindow::formatWindowTitle()`` ——
        只要标题里不含 ``applicationDisplayName`` 就补一句 ``" - " + 应用名``。

        实现放在 :mod:`linx.ui.wintitle`（``main.py`` 已经给整个应用装了一遍
        事件过滤器）。这里再调一次是为了**不依赖 main.py** 也能对：测试与出图
        脚本都是直接造这扇窗、不走 ``main.py``。
        """
        wintitle.strip_app_suffix(self)

    def changeEvent(self, event) -> None:        # noqa: N802 - Qt 命名
        """标题一变就重写原生标题（Qt 内部也会改标题，兜住那些路径）。"""
        super().changeEvent(event)
        if event.type() == QEvent.WindowTitleChange:
            self._sync_native_title()

    def showEvent(self, event) -> None:          # noqa: N802 - Qt 命名
        """窗口创建后才拿得到 HWND —— 首次显示要再补一次。"""
        super().showEvent(event)
        self._sync_native_title()

    def _update_counts(self) -> None:
        """「发送文件 / 发送人数」两个计数（原版 0 起步，跟着选中行数涨）。

        ★ 1.9.37（§2.181）：本机行可选中，但**它不算人头**（不是 ``Peer``，
        发不出去）⇒ 人数只数对端。为免用户看到"选了 1 行却写 0"以为坏了，
        本机在选中集里时给标签挂一句 tooltip 说明。
        """
        self.file_count_label.setText(tr('发送文件: {0}').format(len(self._files)))
        self.people_label.setText(tr('发送人数: {0}').format(len(self._selected_ips())))
        self.people_label.setToolTip(
            tr("本机不是发送对象：选中它不会计入人数，也不会真的发给自己")
            if self._self_selected()
            else ""
        )

    def _selected_ips(self) -> list[str]:
        """当前选中的 IP（**含本机那一行**）。

        ★ 1.9.60（§2.214）：**本机也参与发送**。原版「与多人对话」勾上自己
        照样能发（文字和图片都会落进"和自己对话"），用户明确要求对齐。

        1.9.37 当时恒跳过本机，理由是"本机不是 ``Peer``，``send_text`` 会返回
        一条'不在线'却被算进已发送" —— 那是当时的权宜。现在 ``engine`` 里
        ``is_self()`` 会把它引到 ``_self_echo()``（本地落库 + 回显，不发报文），
        所以直接放行即可。
        """
        model = self.table.selectionModel()
        if model is None:
            return []
        rows = sorted({index.row() for index in model.selectedRows()})
        out: list[str] = []
        for r in rows:
            if not (0 <= r < len(self._peers)):
                continue
            peer = self._peers[r]
            if peer is not None:
                out.append(peer.ip)
            elif r == 0:
                # 本机那一行：用与 `_self_row()` 完全一致的算法取 IP
                out.append(self._self_ip())
        return out

    def _self_ip(self) -> str:
        """本机那一行对应的 IP（与 :meth:`_self_row` 同一套来源）。"""
        try:
            return str(self._self_row()[-1] or "")
        except Exception:                                   # noqa: BLE001
            return ""

    def _self_selected(self) -> bool:
        """本机那一行（第 0 行）被选中了没有（只影响提示，不参与发送）。"""
        model = self.table.selectionModel()
        if model is None or not self._peers:
            return False
        return any(index.row() == 0 for index in model.selectedRows())

    def _select_ips(self, ips: Iterable[str]) -> None:
        """按 IP 恢复选中（刷新后别把用户刚选好的人丢了）。"""
        wanted = set(ips)
        model = self.table.selectionModel()
        if model is None:
            return
        for row, peer in enumerate(self._peers):
            if peer is not None and peer.ip in wanted:
                model.select(
                    self.table.model().index(row, 0),
                    QItemSelectionModel.Select | QItemSelectionModel.Rows,
                )

    def _apply_row_icon(self, row: int) -> None:
        """给某一行补上"人"图标（大图标模式下才显示）。"""
        item = self.table.item(row, 0)
        if item is None:
            return
        size = 24 if self._large_icons else 16
        item.setIcon(
            icons_mod.icon("person", self.palette.text, size=size)
        )
        self.table.setIconSize(QSize(size, size))

    # ==================================================================
    # 右键菜单
    # ==================================================================

    def _show_user_menu(self, pos) -> None:
        """右键用户表（原版 13 项，§2.143）。"""
        row = self.table.rowAt(pos.y())
        if row >= 0 and row not in {i.row() for i in self.table.selectionModel().selectedRows()}:
            # 右键点到"没选中"的那一行 → 先把它选上（再弹菜单），否则菜单
            # 里的"锁定当前选择的用户"说的不是用户看到的那一行。
            self.table.selectRow(row)
        menu = build_multi_menu(
            self,
            has_selection=bool(self._selected_ips()),
            locked=self._current_locked(),
            pinned=self._current_pinned(),
            large_icons=self._large_icons,
            watch_downloads=self._watch_downloads,
            on_action=self._on_menu_action,
        )
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _current_locked(self) -> bool:
        """选中的行**全部**被锁定 → True（菜单勾选态）。"""
        ips = self._selected_ips()
        return bool(ips) and all(ip in self._locked for ip in ips)

    def _current_pinned(self) -> bool:
        ips = self._selected_ips()
        return bool(ips) and all(ip in self._pinned for ip in ips)

    def _on_menu_action(self, index: int) -> None:
        """菜单项分派 —— 索引顺序就是 :data:`MULTI_MENU_ENTRIES`。"""
        if index == 0:
            self.select_all()
        elif index == 1:
            self.table.clearSelection()
        elif index == 2:
            self.invert_selection()
        elif index == 3:
            self.set_locked(not self._current_locked())
        elif index == 4:
            self.set_locked(False)
        elif index == 5:
            self.set_pinned(not self._current_pinned())
        elif index == 6:
            self.set_pinned(False)
        elif index == 7:
            self.set_large_icons(True)
        elif index == 8:
            self.set_large_icons(False)
        elif index == 9:
            self.set_watch_downloads(not self._watch_downloads)
        elif index == 10:
            self._open_history()
        elif index == 11:
            self._search()
        elif index == 12:
            self.reload()

    # ---- 菜单动作（都做成公开方法，测试直接调） ----

    def select_all(self) -> None:
        """全选（原版菜单第 1 项）。"""
        self.table.selectAll()

    def invert_selection(self) -> None:
        """反选：逐行取反（原版菜单第 3 项）。"""
        model = self.table.selectionModel()
        if model is None:
            return
        chosen = {index.row() for index in model.selectedRows()}
        self.table.clearSelection()
        for row in range(self.table.rowCount()):
            if row not in chosen:
                model.select(
                    self.table.model().index(row, 0),
                    QItemSelectionModel.Select | QItemSelectionModel.Rows,
                )

    def set_locked(self, locked: bool) -> None:
        """锁定 / 解除锁定选中的用户。

        锁定的语义照原版：**刷新后仍然置前显示**、名字加粗。同时写进
        ``Peer.locked``（模型里本来就有这个字段，飞秋的 UI 功能）。
        """
        engine = getattr(self.app, "engine", None)
        for ip in self._selected_ips():
            if locked:
                self._locked.add(ip)
            else:
                self._locked.discard(ip)
            peer = engine.get_peer(ip) if engine is not None else None
            if peer is not None:
                peer.locked = locked
        self.reload()

    def set_pinned(self, pinned: bool) -> None:
        """把选中的用户置顶 / 取消置顶（原版"置前"）。"""
        for ip in self._selected_ips():
            if pinned:
                self._pinned.add(ip)
            else:
                self._pinned.discard(ip)
        self.reload()

    def set_large_icons(self, large: bool) -> None:
        """大图标 / 小图标（原版菜单第 8、9 项）。"""
        self._large_icons = bool(large)
        for row in range(self.table.rowCount()):
            self.table.setRowHeight(
                row, _ROW_HEIGHT_LARGE if self._large_icons else _ROW_HEIGHT
            )
            item = self.table.item(row, 0)
            if item is None:
                continue
            if self._large_icons:
                self._apply_row_icon(row)
            else:
                item.setIcon(QIcon())

    def set_watch_downloads(self, watch: bool) -> None:
        """「文件下载监视」：下面那张表改看**接收方向**的任务。"""
        self._watch_downloads = bool(watch)
        if self._watch_downloads:
            # 两个方向互斥：同一张表只能显示一边
            self._watch_send = False
            self.watch_btn.setChecked(False)
        self._reload_files()

    # ==================================================================
    # 待发资料
    # ==================================================================

    def add_paths(self, paths: Iterable[str]) -> int:
        """往「发送资料」里加文件/目录，返回真正加进去的条数。

        ★ 去重按 ``os.path.normpath`` 后的**绝对路径**：拖放来的路径在
        Windows 上是正斜杠（``C:/a/b.txt``），不去重的话同一个文件拖两次会
        在右边出现两条，发的时候还会发两遍。
        """
        added = 0
        for raw in paths:
            path = os.path.normpath(os.path.abspath(str(raw)))
            if not os.path.exists(path):
                continue
            if path in self._files:
                continue
            self._files.append(path)
            added += 1
        if added:
            # ★ 1.9.38（§2.188）：监视态下这张表显示的是**传输进度**，加进来的
            #   待发文件根本看不见 ⇒ 用户以为"拖了没反应"。加东西就退回待发视图。
            if self._watch_send or self._watch_downloads:
                self.watch_btn.setChecked(False)   # 触发 _on_watch_send(False)
            self._reload_files()
        return added

    def clear_files(self) -> None:
        """清空待发资料（「取消」按钮 / 发完之后）。"""
        self._files.clear()
        self._reload_files()

    def _reload_files(self) -> None:
        """刷新右栏：图标区 + 明细表 + 「发送文件」计数。

        三种数据源（同一张表只能显示一种）：
          * 默认：``self._files``（待发清单）；
          * 「发送文件监视」：引擎里**正在发**的任务；
          * 「文件下载监视」：引擎里**正在收**的任务。
        """
        self.file_icons.clear()
        self.file_table.setRowCount(0)

        if self._watch_send or self._watch_downloads:
            self._fill_from_transfers()
        else:
            self._fill_from_pending()
        self._update_counts()

    def _fill_from_pending(self) -> None:
        for path in self._files:
            name = os.path.basename(path.rstrip("/\\")) or path
            is_dir = os.path.isdir(path)
            icon = icons_mod.icon("folder" if is_dir else "file", self.palette.text)
            item = QListWidgetItem(icon, name)
            item.setToolTip(path)
            self.file_icons.addItem(item)
            self._append_file_row(
                name,
                tr("文件夹") if is_dir else _file_kind(path),
                "" if is_dir else _human_size(os.path.getsize(path)),
                path,
            )

    def _fill_from_transfers(self) -> None:
        engine = getattr(self.app, "engine", None)
        if engine is None:
            return
        # 只看**当前选中的那些人**：原版这个面板就是"发给他们几个的进度"。
        wanted = set(self._selected_ips())
        try:
            tasks = list(engine.all_transfers())
        except Exception:                                  # noqa: BLE001
            log.exception("读传输任务失败")
            return
        from ..model.message import Direction

        for task in tasks:
            if wanted and task.peer_ip not in wanted:
                continue
            outgoing = getattr(task, "direction", None) == Direction.OUT
            if outgoing != bool(self._watch_send):
                continue
            attachment = getattr(task, "attachment", None)
            if attachment is None:
                continue
            name = attachment.name
            icon = icons_mod.icon("file", self.palette.text)
            item = QListWidgetItem(icon, name)
            item.setToolTip(f"{name}（{task.percent():.0f}%）")
            self.file_icons.addItem(item)
            self._append_file_row(
                name,
                "文件",
                _human_size(getattr(attachment, "size", 0)),
                f"{task.peer_ip} · {task.state} · {task.percent():.0f}%",
            )

    def _append_file_row(self, name: str, kind: str, size: str, path: str) -> None:
        row = self.file_table.rowCount()
        self.file_table.insertRow(row)
        for column, text in enumerate((name, kind, size, path)):
            item = QTableWidgetItem(text)
            item.setToolTip(text)
            self.file_table.setItem(row, column, item)

    def _on_watch_send(self, checked: bool) -> None:
        self._watch_send = bool(checked)
        if self._watch_send and self._watch_downloads:
            self._watch_downloads = False
        self._reload_files()
        # 监视态要跟着传输进度动，顺手起一个 1 秒的刷新（原版是实时刷）。
        timer = getattr(self, "_watch_timer", None)
        if self._watch_send or self._watch_downloads:
            if timer is None:
                timer = QTimer(self)
                timer.setInterval(1000)
                timer.timeout.connect(self._reload_files)
                self._watch_timer = timer
            timer.start()
        elif timer is not None:
            timer.stop()

    def _pick_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, tr("选择要发送的文件"))
        if paths:
            self.add_paths(paths)

    def _pick_folder(self) -> None:
        path = QFileDialog.getExistingDirectory(self, tr("选择要发送的文件夹"))
        if path:
            self.add_paths([path])

    # ==================================================================
    # 拖放
    # ==================================================================

    def eventFilter(self, watched, event):   # noqa: N802 - Qt 命名
        """让右栏图标区、消息区、输入框都能接住拖进来的文件（都进待发队列）。"""
        if watched is getattr(self, "file_icons", None):
            if event.type() == event.Type.DragEnter and event.mimeData().hasUrls():
                event.acceptProposedAction()
                return True
            if event.type() == event.Type.Drop:
                self._drop_paths(event)
                return True
        if self._filter_file_drop(watched, event):
            return True
        return super().eventFilter(watched, event)

    def _drop_widgets(self) -> tuple:
        """拖放接管的控件：消息区 / 输入框 **及其 viewport**（§2.188）。

        ``QTextEdit`` / ``QTextBrowser`` 自己就接拖放，但它们对"文件 URL"的处理
        是**当纯文本插进去** —— 用户把文件拖到输入框上，得到的是一行
        ``file:///C:/...``，而不是右边「发送资料」里多一条。消息区能侥幸管用
        只是事件冒泡的实现细节，不该依赖。

        所以这几个控件上都装事件过滤器，**明确**把带 URL 的拖放拦下来交给
        :meth:`_drop_paths`（与单聊窗 ``chat_window._drop_widgets`` 同一套）。
        """
        widgets = []
        for name in ("message_view", "input"):
            widget = getattr(self, name, None)
            if widget is None:
                continue
            widgets.append(widget)
            viewport = widget.viewport()
            if viewport is not None:
                widgets.append(viewport)
        return tuple(widgets)

    def _watch_inner_drops(self) -> None:
        for widget in self._drop_widgets():
            widget.installEventFilter(self)

    def _filter_file_drop(self, obj, event) -> bool:
        """消息区 / 输入框上的文件拖放 → 进「发送资料」队列（§2.188）。

        :return: ``True`` = 事件已被这里吃掉（别让 ``QTextEdit`` 再插一行路径）。
        """
        if obj not in self._drop_widgets():
            return False
        etype = event.type()
        # 先判类型再取 mimeData —— 别的事件（Paint / KeyPress…）没有 mimeData()
        if etype not in (QEvent.DragEnter, QEvent.DragMove, QEvent.Drop):
            return False
        mime = event.mimeData()
        if mime is None or not mime.hasUrls():
            return False
        if etype == QEvent.Drop:
            self._drop_paths(event)
            return True
        event.acceptProposedAction()
        return True

    def dragEnterEvent(self, event) -> None:    # noqa: N802 - Qt 命名
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dropEvent(self, event) -> None:         # noqa: N802 - Qt 命名
        self._drop_paths(event)

    def _drop_paths(self, event) -> None:
        """把拖进来的路径加进「发送资料」队列 —— **不发送、也不写进输入框**。

        发送要等用户在左边选好人、再点「发送(S)」（原版就是这个节奏）。
        """
        paths = paths_from_mime(event.mimeData())
        if paths:
            added = self.add_paths(paths)
            if added:
                self._show_hint(tr('已加入 {0} 个资料，选好发送人后点「发送」').format(added))
            event.acceptProposedAction()

    # ==================================================================
    # 发送
    # ==================================================================

    def _on_send(self) -> bool:
        """「发送(S)」：文本 + 资料，**逐个私聊**发给每个选中的人。

        这是原版的群发语义：不是群聊，谁回复都进各自的单聊窗。

        :return: 是否**至少发出给一个人**（``_on_send_and_close`` 拿它决定
            关不关窗；1.9.37 起不再靠解析提示文字前缀）。
        """
        engine = getattr(self.app, "engine", None)
        if engine is None:
            self._show_hint("引擎还没启动")
            return False

        # ``toPlainText()`` 会把输入框里的内嵌图渲染成 U+FFFC，必须剔掉 ——
        # 只发截图时它会让"有文字"这个判断误判成真（§2.36 踩过）。
        # ★ 1.9.42：表情是位图 + ImageAltText，用 serialize_text() 还原成码。
        text = self.input.serialize_text().strip()
        ips = self._selected_ips()
        files = list(self._files)
        images = list(getattr(self, "_pending_images", []))
        self_only = self._self_selected()

        if not ips:
            self._show_hint("请先在左边选择要发给谁（Ctrl / Shift 可多选）")
            return False
        if not text and not files and not images:
            self._show_hint("没有要发送的内容")
            return False

        sent = 0
        failed: list[str] = []
        self_ip = self._self_ip()
        skipped_files = False
        for ip in ips:
            try:
                if images:
                    for path in images:
                        self.app.send_image(ip, path)
                if files:
                    # ★ 1.9.60（§2.214）：本机没有文件通道（发给自己只走本地回显，
                    #   而回显只收文字/图片）—— 文件和图片混发时只跳文件，别整条失败。
                    if self_ip and ip == self_ip:
                        skipped_files = True
                    else:
                        engine.send_files(ip, files, text, multicast=True)
                elif text:
                    engine.send_text(ip, text, multicast=True)
                sent += 1
            except Exception as exc:                       # noqa: BLE001
                # 一个人失败不影响其他人 —— 群发本来就是"各发各的"。
                log.exception("群发给 %s 失败", ip)
                failed.append(f"{ip}（{exc}）")

        self._pending_images = []
        self.input.clear()
        if files:
            self.clear_files()

        tail = tr('，{0} 人失败：{1}').format(len(failed), '、'.join(failed)) if failed else ""
        if skipped_files:
            tail += "（本机不收文件，文字和图片已按「与自己对话」记录）"
        self._show_hint(tr('已发送给 {0} 人{1}').format(sent, tail))
        return sent > 0

    def _on_send_and_close(self) -> None:
        """「发送(S)」下拉里的"发送并关闭窗口"。"""
        # 只在**真的发出去了**才关窗，否则用户连"为什么没发"都看不到。
        if self._on_send():
            self.close()

    def _show_hint(self, text: str, msec: int = 4000) -> None:
        """底条左侧的临时提示（原版没有状态行，所以只借用这片空白）。"""
        self.hint.setText(text)
        self._hint_timer.start(msec)

    # ==================================================================
    # 输入区那几个按钮
    # ==================================================================

    def _pick_font(self) -> None:
        font, ok = QFontDialog.getFont(self.input.currentFont(), self, tr("选择字体"))
        if not ok:
            return
        fmt = QTextCharFormat()
        fmt.setFontFamily(font.family())
        if font.pointSizeF() > 0:
            fmt.setFontPointSize(font.pointSizeF())
        self._merge_format(fmt)

    def _pick_color(self) -> None:
        color = QColorDialog.getColor(QColor(self.palette.text), self, tr("选择文字颜色"))
        if not color.isValid():
            return
        fmt = QTextCharFormat()
        fmt.setForeground(color)
        self._merge_format(fmt)

    def _merge_format(self, fmt: QTextCharFormat) -> None:
        cursor = self.input.textCursor()
        if not cursor.hasSelection():
            self.input.mergeCurrentCharFormat(fmt)
            return
        cursor.mergeCharFormat(fmt)

    def _pick_emoticon(self) -> None:
        picker = EmoticonPicker(self)
        picker.picked.connect(self._insert_token)
        picker.facePicked.connect(self._queue_face)
        pos = self.mapToGlobal(self.rect().topLeft())
        picker.move(pos.x() + 20, pos.y() + 120)
        picker.show()

    def _insert_token(self, token: str) -> None:
        # ★ 1.9.42：插位图（正文存报文码），与原版输入框一致（§2.192）。
        self.input.insert_emoticon(token)

    def _queue_face(self, path: str) -> None:
        """图片表情 / 截图：放进输入区等发送（与「发送图片」同一条路，§2.36）。"""
        self.add_pending_image(path)

    def add_pending_image(self, path: str) -> None:
        """把一张图**插进输入框**等发送（照抄单聊窗 ``ChatWindow.add_pending_image``）。

        ★ 1.9.37（§2.182）：这张窗以前只把路径塞进 ``_pending_images``、输入区
        里**什么都没有**（截完图看不见自己截了什么）。现在和单聊 / 群聊一样：
        输入框里插缩略图，点「发送(S)」才真的发出去。
        """
        if not path or not os.path.isfile(path):
            self._show_hint("图片文件不存在，可能已被清理")
            return
        self._pending_images = list(getattr(self, "_pending_images", [])) + [path]
        image = QImage(path)
        if not image.isNull():
            # ★ 1.9.57（§2.211）：与单聊窗一致，预览放大到 360 宽
            if image.width() > 360:
                image = image.scaledToWidth(360, Qt.SmoothTransformation)
            cursor = self.input.textCursor()
            cursor.movePosition(QTextCursor.End)
            cursor.insertImage(image)
            cursor.insertText("\n")
        self.input.setFocus()
        self._show_hint("图片已放进输入区，点「发送」发出去")

    def _on_image_pasted(self, path: str) -> None:
        """剪贴板粘来一张图（§2.172）：登记待发队列，缩略图 ``ChatInput`` 已插好。

        与「已选图片」共用 ``_pending_images``；剪贴板里的图是临时 PNG，
        点「发送」时才真正读它。
        """
        if not path or not os.path.isfile(path):
            self._show_hint("粘贴的图片已失效，请重新粘贴")
            return
        self._pending_images = list(getattr(self, "_pending_images", [])) + [path]
        self._show_hint("图片已放进输入框，点「发送」发出去")

    def _on_files_pasted(self, paths: list[str]) -> None:
        """剪贴板粘来文件：进「发送资料」队列（与拖放同一条路），不写输入框。

        2026-12-19 用户：粘贴文件应进待发送状态，而不是把路径名写进录入框。
        """
        if not paths:
            return
        added = self.add_paths(paths)
        if added:
            self._show_hint(
                tr('已加入 {0} 个资料，选好发送人后点「发送」').format(added)
            )

    def _pick_image(self) -> None:
        """「发送图片」：多选图 → 逐张放进输入区（选完**不**自动发，§2.174 口径）。"""
        paths, _ = QFileDialog.getOpenFileNames(
            self, tr("选择要发送的图片"), "",
            "图片 (*.png *.jpg *.jpeg *.gif *.bmp *.webp);;所有文件 (*.*)",
        )
        for path in paths:
            self.add_pending_image(path)

    # ------------------------------------------------------------------
    # 截图（剪刀 + 独立的 ▾，§2.151 / §2.175）
    # ------------------------------------------------------------------

    def _build_screenshot_menu(self) -> QMenu:
        """▾ 拉出来的两项菜单 —— 与单聊 / 群聊窗**共用**同一份实现与同一个配置。"""
        menu = ui_widgets.build_screenshot_menu(
            self, self._screenshot_hide_window(), self._set_screenshot_hide
        )
        self._shot_menu = menu
        return menu

    def _popup_shot_menu(self) -> None:
        """点 ▾ 弹菜单（不挂 setMenu，§2.177）。"""
        ui_widgets.popup_menu_below(self.shot_arrow, getattr(self, "_shot_menu", None))

    def _screenshot_hide_window(self) -> bool:
        return bool(getattr(self.app.settings, "screenshot_hide_window", False))

    def _set_screenshot_hide(self, hide: bool) -> None:
        update = getattr(self.app, "update_settings", None)
        if update is not None:
            update(screenshot_hide_window=bool(hide))
        else:                              # 测试里的假 app 没有这个口
            setattr(self.app.settings, "screenshot_hide_window", bool(hide))
        menu = getattr(self, "_shot_menu", None)
        if menu is not None:
            ui_widgets.sync_screenshot_menu(menu, bool(hide))

    def _pick_screenshot(self) -> None:
        """截图：走主窗那套（截完自动进 ``_pending_images``）。

        ★ 1.9.11（§2.151）：以前这里 ``getattr(self.app, "start_screenshot", None)``
        拿到的永远是 ``None`` —— ``LinxApp`` 上根本没有这个方法，于是这颗按钮
        点了只提示"当前环境不支持截图"，是个**假按钮**。现在 app 层真有了
        截图入口（MainWindow 注入），拿不到才是真的环境不支持。
        """
        starter = getattr(self.app, "start_screenshot", None)
        if starter is None or not starter(self._queue_face, self, self):
            self._show_hint("当前环境不支持截图")

    def _copy_all(self) -> None:
        self.input.selectAll()
        self.input.copy()
        cursor = self.input.textCursor()
        cursor.clearSelection()
        self.input.setTextCursor(cursor)
        self._show_hint("已复制")

    # ==================================================================
    # 历史 / 搜索
    # ==================================================================

    def _open_history(self) -> None:
        """「查看全部聊天记录」：有选中就看那个人的，没选中就看全部。"""
        ips = self._selected_ips()
        viewer = HistoryViewer(self.app, ips[0] if ips else None, palette=self.palette)
        viewer.show()
        self._history_viewer = viewer

    def _search(self) -> None:
        """「搜索」：过滤用户表（按名字 / 主机 / 登录名 / 组名）。"""
        text, ok = QInputDialog.getText(
            self, tr("搜索"), "用户名 / 主机 / 登录名 / 组名含：", text=self._filter
        )
        if not ok:
            return
        self._filter = text.strip()
        self.reload()

    # ==================================================================
    # 关窗
    # ==================================================================

    def closeEvent(self, event) -> None:        # noqa: N802 - Qt 命名
        timer = getattr(self, "_watch_timer", None)
        if timer is not None:
            timer.stop()
        self.closed.emit()
        super().closeEvent(event)
