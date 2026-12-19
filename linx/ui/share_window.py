"""文件共享窗（§2.83 私有通道 + §2.84 原版通道）—— 全面对标原版飞秋那颗按钮。

原版那颗按钮（底排第 1 行第 2 颗，橙色文件夹图标）点开的是**一个聚合窗口**：
把所有在线用户「无密码保护」的共享文件摊在一张表里。窗口标题就是原版
那句原文（连括号里的说明一起，实测于 `feiq.exe` 偏移 `0x1145602`）::

    所有无密码保护的共享文件(打开某用户的聊天对话框中的共享文件按钮打开有密码的共享文件)

所以这一版照它做 —— **没有左侧好友树**，一张表 + 「来自于」列区分是谁的。
挑某个人单独看是从聊天窗/联系人右键那颗进（``select_peer(ip)`` 只负责把
他的行选中）。

::

    ┌ 所有无密码保护的共享文件(打开某用户的…) ─────────────────────────┐
    │ 名称(可双击打开目录)  │类型│  大小  │修改时间          │下载次数│来自于│
    │ ☐ 📁 PerfLogs         │目录│  目录  │2019-12-07 17:14:52│  0   │虚拟w10(…│
    │ ☐    报告.pdf         │文件│ 2KB    │2026-10-26 20:11:00│  3   │张三(…│
    ├──────────────────────────────────────────────────────────────────┤
    │[设置我的共享文件][全选][全不选][刷新][下载]                [退出] │
    └──────────────────────────────────────────────────────────────────┘

按钮文案全部照原版（**从 exe 里搜 UTF-16LE 得到的**，不是猜的，见 §2.84；
**左右次序**是 2026-11-16 对着原版窗口截图逐个点的，见 §2.133）：

=================  ========================================
原版原文            位置
=================  ========================================
设置我的共享文件    左下第 1 颗（**最左**，不是最右）
全选               左下第 2 颗
全不选             左下第 3 颗
刷新               左下第 4 颗
下载               左下第 5 颗
退出               右下（**不是"关闭"**）
=================  ========================================

列头同样照抄，第一列那个括号也是原版带的：``名称(可双击打开目录)``。
"""
from __future__ import annotations

import logging
import os
import time
from typing import Optional

from PySide6.QtCore import QItemSelectionModel, QSize, Qt, QUrl
from shiboken6 import isValid
from PySide6.QtGui import QDesktopServices, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..model import share_proto
from ..model import share as share_io
from .theme import Palette, get_palette
from ..i18n import tr, TrTable

#: 本机条目在表里的 ``ip``：空串（本机没有对端地址）。
#: 用它区分"这一行是我自己共享的"和"这一行是从别人那儿要来的"。
LOCAL_IP = ""

#: 「回到上层」那一行的来源标记与名字。进到某个目录里之后，它在第一行，
#: 双击就像资源管理器里的 ``..`` 一样退一层（用户 2026-10-27 点名要这个，
#: 不要按钮）。
UP_SOURCE = "up"
UP_NAME = ".."

#: 本机共享清单的缓存秒数（见 :meth:`ShareWindow._local_entries`）
LOCAL_TTL_S = 5.0

#: 表头 —— **原文照抄**（含第一列括号里的提示，原版就有）。
COLUMNS = TrTable((
    tr("名称(可双击打开目录)"),
    tr("类型"),
    tr("大小"),
    tr("修改时间"),
    tr("下载次数"),
    tr("来自于"),
))

#: 窗口标题 —— 原版 `feiq.exe` 偏移 `0x1145602` 的原文。
TITLE = (
    "所有无密码保护的共享文件"
    "(打开某用户的聊天对话框中的共享文件按钮打开有密码的共享文件)"
)

#: ★ 1.9.0（用户 2026-11-19）：**从聊天窗/联系人右键进来**的那份是原版的另一个窗口，
#: 标题就叫「文件共享」（原版截图里没有后半截括号说明）。它**只服务一个人** ——
#: 表里只有对方的共享，没有本机那几行，也就没有「来自于」这一列。
TITLE_PEER = "文件共享"

#: 「来自于」列的下标。单对端模式下整列隐藏（只有一个来源，写了也是废话）。
COLUMN_SOURCE = 5

#: 点「刷新」后多久还没回应，就把状态行换成"对方可能没开共享"。
NO_ANSWER_HINT_MS = 3000

#: 列宽（逻辑像素）。名称吃满剩余，其余按原版那种紧凑宽度。
#: ★ 1.8.43（§2.133）：量法 —— 原版截图 ``_ref/orig_share_zoom.png`` 是 **2 倍**
#:   图（行距 34px、9pt 字高 32px），先找出贯穿整段表格的竖分隔线
#:   ``x = 546 / 646 / 766 / 1026 / 1146``（表格左边 250、右边 1551），
#:   再 ``/2`` 折回逻辑像素：
#:
#:   ========  =====  ==============================================
#:   列        逻辑宽  依据（逐列读原版）
#:   ========  =====  ==============================================
#:   名称      148    复选框 13 + 目录小图标 12 + 名字
#:   类型       50    ``目录`` / ``文件`` 两个字
#:   大小       68    ``1017.4MB`` 整串 58px + 单元格左右留白
#:   修改时间  130    ``2026-11-16 21:53:26`` 整串 118px
#:   下载次数   60    表头四个字 48px
#:   来自于    202  ``PC(PC-DEV2)192.168.240.1(PC`` 正好截到这里
#:   ========  =====  ==============================================
#:
#:   旧值 ``{1:56, 2:84, 3:150, 4:72, 5:96}`` 的来自于只有 96px，原版那一串
#:   直接被截成 ``虚拟w10`` —— 用户截图里两边最刺眼的差别就是这一列；
#:   后来量成 ``{1:46, 2:88, 3:148, 4:62, 5:210}`` 是把「大小」量宽了 28px
#:   （88 vs 60），表里数字就不在原版那个位置上了。
#:   最后「大小」再取 **96**（原版量出来 60）：原版用宋体 9pt，我们是微软雅黑，
#:   ``1017.4MB`` 就要 58px；实际共享 11 GB 的目录写出来是 ``11490.7MB``（用户
#:   2026-11-19 截图里被截成 ``11490.7…``）—— **切字比这一列宽 36px 更糟**。
#:   宁可整张表宽一点，也不能把数字截了。
_COLUMN_WIDTHS = {1: 50, 2: 96, 3: 130, 4: 60, 5: 202}

#: ★★★ 1.9.2（用户 2026-11-19 第二轮："精准对齐"）：**单对端窗整套尺寸是
#: 从用户那张原版截图里逐像素量出来的**，别再凭感觉调。量法（截图 573×426，
#: 1 倍图，不是 2 倍）：
#:
#:   表格白底区 x=12..564（宽 **553**）、表头 y=43..60、行距 **17**；
#:   竖网格线 ``#f0f0f0`` 在 **x=183 / 243 / 334 / 455 / 515**（右边界 565）
#:   ⇒ 六列宽 = **171 / 60 / 91 / 121 / 60 / 50**，合计正好 553
#:   （最后那一列**表头是空的、每行也全是空的**，实测该列 0 个暗像素 ——
#:     原版把「来自于」的列头和内容都清空但**列还在**，所以右边不是空白，
#:     是一条 50px 的空列；我们照做，别把它隐藏掉）；
#:   横网格线 ``#f0f0f0`` 在 y=62,79,…,368（步长 17），**只有 1 行数据也一路
#:     画到底** —— 原版那张表底色区一直线到底，不是只画有数据的行。
#:
#: 「名称」列宽 171 是**实测值**，不再按视口补满（单对端窗不做 ``_fit_name_column``）。
#:
#: ★ 实际落地时前五列照抄实测值，**第 6 列不设定值、改成 ``Stretch``**：
#:   表的 viewport 是 551（表宽 553 含左右各 1px 边框），551-503=48，
#:   和第 6 列那条约 49px 的空列对得上。设成定值 50 反而撑出 2px 的横向
#:   滚动条（用户："底部也没有滚动条"要的是**该有的时候才**出现）。
_COLUMN_WIDTHS_PEER = {0: 171, 1: 60, 2: 91, 3: 121, 4: 60, 5: 50}

#: 「名称」列初始宽度（逻辑像素）。★ 1.9.0 起这一列改成**可拖动**，不再 Stretch
#: （Stretch 会把列宽吃掉，用户拉宽别的列时永远出不来横向滚动条）；
#: 聚合窗首次显示时用 :meth:`ShareWindow._fit_name_column` 按视口宽度补满。
_NAME_WIDTH = 148

#: 窗口尺寸 —— 原版聚合窗（含边框）逻辑 669×513，内容区宽 655。
#: ★ 1.9.0：「大小」列加宽到 96（见上），六列合计 686 ⇒ 窗口同步放 22px 到 700，
#: 否则一打开就挂着横向滚动条（滚动条只在用户**自己拉宽**列的时候才该出现）。
_WINDOW_SIZE = (700, 513)

#: ★ 1.9.2：单对端窗尺寸。原版那张截图外框 573×426，其中标题条约 28px，
#: 客户区 ≈ 573×398，左右留白 12 / 8（表宽正好 553 = 六列之和）。
_PEER_SIZE = (573, 398)

#: 单对端窗底部那排按钮的**实测宽度**（原版 6 颗，从左到右）与行高。
#: 量自同一张截图：x=11..73 / 105..167 / 195..257 / 282..352 / 374..463 / 489..551，
#: y=392..412（**高 21**）。按钮之间是**摊开**的（各约 25px 空隙），
#: 不是我们原来那样"挤在左边、右边留一大条"。
_PEER_BUTTON_WIDTH = {"全选": 63, "全不选": 63, "刷新": 63,
                      "下载": 71, "下载并退出": 90, "退出": 63}
_PEER_BUTTON_HEIGHT = 21

#: 单对端窗表头高度。原版截图 y=43..62（客户区 15..34）⇒ **19**。
#: 皮肤 QSS 的 `QHeaderView::section { padding: 6px }` 会把表头顶到 32px。
_PEER_HEADER_HEIGHT = 19

#: 行高与图标边长 —— 原版行距 34px(2 倍图) ⇒ **17 逻辑像素**；
#: 目录那颗小文件夹图标 24px(2 倍图) ⇒ **12 逻辑像素**。
_ROW_HEIGHT = 17
_ICON_SIZE = 12

#: 网格线相对表格底色的加深量（%）。原版是纯白底 + ``#f0f0f0`` 线（约等于
#: ``darker(106)``）。我们各皮肤底色不一定是白，所以按"底色加深 6%"算 ——
#: 任何皮肤上都能看见一档，又不会像 ``#a0a0a0`` 那样抢眼。
_GRID_DARKER = 106


def _parent_rel(rel: str) -> str:
    """``soft\\sub`` → ``soft``；``soft`` → ``""``（回到"根清单"那一层）。

    ★ 这里的空串**不是**"共享目录里面那一层"，而是**共享目录自己那一条**：
    对外发布的根清单只有一条 ``soft``，双击它才算进到里面。
    """
    rel = (rel or "").replace("/", "\\").strip("\\")
    if not rel:
        return ""
    return rel.rsplit("\\", 1)[0] if "\\" in rel else ""


def _show_rel(rel: str) -> str:
    """路径显示成 ``soft / sub`` 这种（``\\`` 在界面上太挤）。"""
    return " / ".join(p for p in (rel or "").replace("/", "\\").split("\\") if p)


def _skin_of(app) -> str:
    return str(getattr(getattr(app, "settings", None), "skin", "") or "apple_light")


def _peer_name(app, ip: str) -> str:
    """IP → 显示名（拿不到就退回 IP）。状态栏那种一句话里用它。"""
    try:
        peer = app.peer(ip)
    except Exception:                                            # pragma: no cover
        peer = None
    return (peer.display_name if peer else "") or ip


def _kind_icon(is_dir: bool):
    """名称列那颗小图标 —— **只有目录有，文件没有**（原版截图逐行看出来的）。

    ★ 1.8.43（§2.133）：原版名称列是「复选框 + 目录小图标 + 名字」，
    但**文件行不画图标**，文件名照样缩进到目录名那个位置（跟文件夹图标等宽）。
    以前给文件也画了一个蓝色文档图标，原版没有这东西，逐像素比就露馅。

    文件行给一张**全透明**的同尺寸位图：看不见，但照样占住图标那一格 ——
    Qt 的表格只有在图标非空时才留出图标宽度，直接不给图标会让文件名左移 12px。
    """
    from PySide6.QtGui import QIcon, QPixmap

    from . import icons

    size = _ICON_SIZE
    if is_dir:
        return icons.icon("folder", "#c8993c", size=size)
    blank = QPixmap(size, size)
    blank.fill(Qt.transparent)
    return QIcon(blank)


def _peer_from_text(app, ip: str) -> str:
    """「来自于」列：原版四段 ``显示名(主机名)IP(登录名)``（§2.117 / §2.133）。

    原版截图逐字：``PC(PC-DEV2)172.24.16.1(PC)``、
    ``虚拟w10(PC-PEER)192.168.28.89(haha)``。以前我们只塞
    ``peer.display_name``，列里就一个 ``虚拟w10``，和原版差三截。

    ★ 第四段是**登录名**、不是昵称 —— 证据就是第二个样本：
    那台机器的昵称是 ``虚拟w10``、Windows 登录名是 ``haha``，原版括号里写
    ``haha``。所以取 ``login_name``，没给登录名才退回昵称。
    """
    try:
        peer = app.peer(ip)
    except Exception:                                            # pragma: no cover
        peer = None
    if peer is None:
        return ip
    try:
        return app.engine.share_from_text(
            peer.display_name,
            str(getattr(peer, "host", "") or ""),
            str(getattr(peer, "ip", "") or ip),
            str(getattr(peer, "login_name", "") or getattr(peer, "name", "") or ""),
        )
    except Exception:                                            # pragma: no cover
        return peer.display_name or ip


class PasswordDialog(QDialog):
    """输「对方的共享密码」。

    ★ 为什么不用 ``QInputDialog.getText``：它**回答不了"我敲的字到底进没进框"**。
    1.7.1 的报障就是这么来的 —— 抓包显示我们发出去的**根本不是用户以为的密码**
    （两个空格 0x20 0x20，README §2.86），而密码框本来就不显示字，界面上
    完全看不出"框是空的"。用户只能看到对端回一句"密码不正确"。

    现在这个框给的是三件事：

      * 打开时**强行抢前台**（``raise_`` + ``activateWindow`` + 显式
        ``setFocus``）：主窗置顶、贴顶收起、从托盘还原都不影响输密码；
      * ★ 1.7.4：**「显示密码」勾选框**。这是这次事故的**真正病根** ——
        密码框按惯例不回显，用户看到的"两个空格"其实是两个**下划线**
        （抓包定案：原版自己发的是 ``5F 5F 00``，见 README §2.84 ⑱/⑲）。
        不看一眼明文，这种误判完全无从自纠 —— 勾上就变明文，
        一眼能认出是 ``__`` 还是 ``  ``；"字有没有进框"这件事也一并解决了；
      * 回车 = 确定，Esc = 取消（跟原生对话框一模一样，不改用户习惯）。

    ★ 1.7.7：**框下面那行常驻诊断信息删掉了**。1.7.2 为了自证"字进没进框"，
    在框下面实时打"已输入 N 个字符 / 还没输入任何字符 —— 敲键盘没反应……"，
    用户看到的第一反应就是"这是调试信息"（他原话）。他说得对：那是给开发者看的，
    不是给用户看的，而「显示密码」勾选框已经把同一件事交给用户自己确认了。
    唯一保留的是**到上限**那一刻的一句提示 —— ``QLineEdit`` 超 ``maxLength``
    是**静默截断**（粘贴一长段文字尤其明显），不说会让人以为整段都进去了。

    "纯空白也算没输"由调用方判，这里只负责**如实交出**框里的原文。
    """

    def __init__(self, parent: Optional[QWidget], who: str) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("请输入密码"))
        self.setModal(True)
        self.setMinimumWidth(340)

        self.label = QLabel(tr('请输入 {0} 的共享密码').format(who))
        self.edit = QLineEdit()
        self.edit.setEchoMode(QLineEdit.Password)
        # ★ 1.7.6：输入上限。原版**没有**设（举证见 `share_proto.PWD_MAX_CHARS`），
        #   这个 256 是我们按"报文体积 + 真实口令长度"定的工程值。上限只加在框上：
        #   协议层收发照旧不截断，对端发来更长的也照比。
        self.edit.setMaxLength(share_proto.PWD_MAX_CHARS)
        # ★ 1.7.4：明文开关。密码框不回显 ⇒ "两个下划线"和"两个空格"在界面上
        #   一模一样（都是一串圆点），用户因此把 `__` 报成了"两个空格"，白查
        #   了两轮（README §2.84 ⑰/⑱）。这里让人能自己看一眼。
        self.show_pwd = QCheckBox(tr("显示密码(&S)"))
        # ★ 1.7.7：这行平时**不显示**（不是设空文字，是 hide() —— 空标签仍会
        #   占住一行高度，对话框会莫名多出十几像素空白）。只有到上限才冒出来。
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.hint.hide()

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText(tr("确定"))
        buttons.button(QDialogButtonBox.Cancel).setText(tr("取消"))

        box = QVBoxLayout(self)
        box.addWidget(self.label)
        box.addWidget(self.edit)
        box.addWidget(self.show_pwd)
        box.addWidget(self.hint)
        box.addWidget(buttons)

        self.edit.textChanged.connect(self._on_text_changed)
        self.show_pwd.toggled.connect(self._on_show_password)
        self.edit.returnPressed.connect(self.accept)      # 回车 = 确定
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self._on_text_changed("")

    def _on_show_password(self, shown: bool) -> None:
        """勾上「显示密码」→ 框里变成明文（不动光标位置，边输边看）。"""
        self.edit.setEchoMode(QLineEdit.Normal if shown else QLineEdit.Password)
        self.edit.setFocus(Qt.OtherFocusReason)

    def _on_text_changed(self, text: str) -> None:
        """只在**到上限**时提醒一句，平时不显示任何东西（1.7.7）。

        1.7.2~1.7.6 这里常驻"已输入 N 个字符"，被用户判成调试信息，已删。
        保留这一句是因为 ``QLineEdit`` 超 ``maxLength`` 是**静默截断**：
        粘贴一整段文字时，框里只进前 256 个，不说一声没人会发现。
        """
        limit = share_proto.PWD_MAX_CHARS
        if len(text) >= limit:
            self.hint.setText(tr('已达上限 {0} 个字符，再输也不会进框').format(limit))
            self.hint.show()
        else:
            self.hint.clear()
            self.hint.hide()

    def text(self) -> str:
        """框里的原文（**不做任何 strip** —— 原版就是逐字节比的）。"""
        return self.edit.text()

    def showEvent(self, event) -> None:                    # noqa: N802
        super().showEvent(event)
        # 主窗可能正贴顶收起/置顶，抢一下前台，别让用户的字敲到别的窗口上
        self.raise_()
        self.activateWindow()
        self.edit.setFocus(Qt.OtherFocusReason)
        self.edit.selectAll()


class ShareSettingsDialog(QDialog):
    """「设置我的共享文件」（原版对话框标题是「文件共享设置」）。

    ★ 共享的是一张**清单**：可以加**文件**、也可以加**文件夹**、还可以加好几个
    （§2.84）。原版根清单里 `software` 目录和 `a.txt` 文件同时出现就是这么来的；
    1.6.5 只让挑一个目录，用户当场指出"无法共享单个文件，也无法共享多个"。

    原版那一页还有「共享密码」「密码提示问题」「密码有限期」。
    我们只做前两项 —— 「密码有限期」是"输对密码后多少分钟内不用再输"，
    属于锦上添花，实现它要额外记一堆时间戳，先不做（README §2.84 有说明）。
    """

    def __init__(self, app, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.app = app
        self.setWindowTitle(tr("文件共享设置"))
        self.setMinimumWidth(520)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        root.addWidget(QLabel(tr("共享的文件和文件夹：")))
        self.list = QListWidget()
        self.list.setMinimumHeight(150)
        self.list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        root.addWidget(self.list, 1)
        for path in self._initial_items():
            self._add_item(path)

        row = QHBoxLayout()
        row.setSpacing(6)
        add_files = QPushButton(tr("添加文件…"))
        add_files.clicked.connect(self._pick_files)
        row.addWidget(add_files)
        add_dirs = QPushButton(tr("添加文件夹…"))
        add_dirs.clicked.connect(self._pick_dir)
        row.addWidget(add_dirs)
        remove = QPushButton(tr("移除"))
        remove.clicked.connect(self._remove_selected)
        row.addWidget(remove)
        remove_all = QPushButton(tr("全部移除"))
        remove_all.setToolTip(tr("把清单清空 = 不再共享任何东西"))
        remove_all.clicked.connect(self._remove_all)
        row.addWidget(remove_all)
        row.addStretch(1)
        root.addLayout(row)

        self.enable_check = QCheckBox(tr("允许局域网好友查看我的共享文件"))
        self.enable_check.setChecked(
            bool(getattr(app.settings, "share_enabled", False))
        )
        root.addWidget(self.enable_check)

        row = QHBoxLayout()
        row.setSpacing(6)
        row.addWidget(QLabel(tr("共享密码：")))
        self.pwd_edit = QLineEdit(str(getattr(app.settings, "share_password", "") or ""))
        self.pwd_edit.setEchoMode(QLineEdit.Password)
        self.pwd_edit.setPlaceholderText(tr("为空则所有人无需密码即可查看"))
        # ★ 1.7.6：与「输入密码」那个框同一个上限（`share_proto.PWD_MAX_CHARS`）。
        #   两个框必须一致 —— 否则自己设了个 300 字的密码，别人那边根本输不进去。
        self.pwd_edit.setMaxLength(share_proto.PWD_MAX_CHARS)
        row.addWidget(self.pwd_edit, 1)
        root.addLayout(row)

        row = QHBoxLayout()
        row.setSpacing(6)
        row.addWidget(QLabel(tr("密码提示问题：")))
        self.tip_edit = QLineEdit(
            str(getattr(app.settings, "share_password_tip", "") or "")
        )
        self.tip_edit.setPlaceholderText(tr("可选，可为空"))
        row.addWidget(self.tip_edit, 1)
        root.addLayout(row)

        buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self
        )
        buttons.button(QDialogButtonBox.Ok).setText(tr("确定"))
        buttons.button(QDialogButtonBox.Cancel).setText(tr("取消"))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    # ---- 清单 ----

    def _initial_items(self) -> list[str]:
        """打开对话框时列出来的条目（老配置的 `share_dir` 也算一条）。"""
        raw = [str(p or "").strip() for p in (getattr(self.app.settings, "share_items", None) or [])]
        items = [p for p in raw if p]
        if not items:
            legacy = str(getattr(self.app.settings, "share_dir", "") or "").strip()
            items = [legacy] if legacy else []
        return items

    def items(self) -> list[str]:
        """当前清单里的绝对路径（去重、保序）。"""
        out: list[str] = []
        for row in range(self.list.count()):
            path = str(self.list.item(row).data(Qt.UserRole) or "")
            if path and path not in out:
                out.append(path)
        return out

    def _add_item(self, path: str) -> None:
        path = (path or "").strip()
        if not path or path in self.items():
            return
        is_dir = os.path.isdir(path)
        # 用文字标类型、不用 emoji：Linux 上缺字体时 emoji 会变成方框
        label = tr("文件夹") if is_dir else tr("文件")
        item = QListWidgetItem(f"[{label}] {path}")
        item.setData(Qt.UserRole, path)
        item.setToolTip(path)
        if not os.path.exists(path):
            item.setText(tr('[找不到] {0}').format(path))
        self.list.addItem(item)

    def _pick_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, tr("选择要共享的文件"), "")
        for path in files:
            self._add_item(path)
        if files:
            self.enable_check.setChecked(True)

    def _pick_dir(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, tr("选择要共享的文件夹"), "")
        if folder:
            self._add_item(folder)
            self.enable_check.setChecked(True)

    def _remove_selected(self) -> None:
        for item in self.list.selectedItems():
            self.list.takeItem(self.list.row(item))

    def _remove_all(self) -> None:
        self.list.clear()

    def values(self) -> dict:
        """收集成可以直接丢给 ``update_settings`` 的 kwargs。"""
        items = self.items()
        return {
            # ★ 只写新字段；老字段清空，免得两处都存一份对不上
            "share_items": items,
            "share_dir": "",
            "share_enabled": bool(self.enable_check.isChecked()) and bool(items),
            "share_password": self.pwd_edit.text(),
            "share_password_tip": self.tip_edit.text(),
        }



class ShareTable(QTableWidget):
    """共享窗那张表 —— **自己补横竖网格线**（原版那张表是有格子的）。

    ★★ 为什么不用 ``setShowGrid(True)``：皮肤 QSS 给 item 画背景（
    ``QTreeWidget, …, QTableWidget {{ background-color: … }}`` 那一条），
    Qt 自己画的网格线会被 item 背景整片盖掉。实测证据（1.9.2）：
    ``showGrid()`` 返回 ``True``、``gridlineColor`` 也对，但沿行分隔线取样
    像素**恒等于底色**（``#eef2f6``）—— 用户看到的就是"没有格子"。

    所以 ``showGrid`` 关掉，在 ``paintEvent`` 里 ``super()`` 之后再补线：
    顺序保证线画在最上层（选中的行、勾选的行也一样有线）。

    两条画法照原版截图（§2.137 量法）：

      * **横线一路画到底**：原版那张截图只有 1 行数据，格子却从 y=62
        一直画到 y=368（18 个格位）。所以这里不只画"有数据的行"，
        是按 ``默认行高`` 把整个视口铺满；
      * **竖线画到每列的右边界**，包括最后那条空的「来自于」列。

    颜色取 ``palette().base()`` 加深 6%（原版白底上是 ``#f0f0f0``）。
    """

    def paintEvent(self, event) -> None:            # noqa: N802 - Qt 命名
        super().paintEvent(event)
        if not self._grid_enabled:
            return
        viewport = self.viewport()
        width, height = viewport.width(), viewport.height()
        if width <= 0 or height <= 0:
            return
        # ★ 横线画到哪儿为止 —— 共享窗是"末列撑满"，所以铺满视口；但「与多人
        #   对话」那张表的末列是定宽的，右边还留一片空白，原版那片空白**没有
        #   格子**（§2.148）。子类覆盖 :meth:`_grid_width` 就能改。
        grid_width = self._grid_width(width)
        painter = QPainter(viewport)
        try:
            pen = QPen(self.palette().base().color().darker(_GRID_DARKER))
            pen.setWidth(1)
            painter.setPen(pen)

            # ---- 横线 ----
            # ★ 位置一律用 ``rowViewportPosition`` 算：表格**纵向滚动过**之后
            #   自己累加行高就会错位（第 1 版就是这么写的，滚一下就露馅）。
            rows = self.rowCount()
            step = max(1, self.verticalHeader().defaultSectionSize()
                       or _ROW_HEIGHT)
            y = 0
            first = self.rowAt(0) if rows else -1
            if rows and first >= 0:
                for row in range(first, rows):
                    y = self.rowViewportPosition(row) + self.rowHeight(row)
                    if y > height:
                        break
                    painter.drawLine(0, y - 1, grid_width - 1, y - 1)
            # 有数据也好、空表也好，**剩下的空白区继续按行高铺满** ——
            # 原版那张截图只有 1 行数据，格子照样画到表格底。
            while y < height:
                y += step
                if y - 1 < height:
                    painter.drawLine(0, y - 1, grid_width - 1, y - 1)

            # ---- 竖线 ----
            # 同样按 ``columnViewportPosition`` 算：列被拉宽、表格横向滚动之后
            # 自己累加列宽会整体偏掉。
            for column in range(self.columnCount()):
                if self.isColumnHidden(column):
                    continue
                x = self.columnViewportPosition(column) + self.columnWidth(column)
                if x - 1 < 0:
                    continue
                if x - 1 >= width:
                    break
                painter.drawLine(x - 1, 0, x - 1, height - 1)
        finally:
            painter.end()

    def _grid_width(self, fallback: int) -> int:
        """横线的右端点（不含）。默认铺满视口 = 共享窗那种"末列撑满"的表。"""
        return fallback

    #: 网格开关（默认开）。做成实例属性而不是模块常量，测试里能单独关掉
    #: 去比"有格子和没格子"两张图的像素差。
    _grid_enabled = True


class ShareWindow(QDialog):
    """文件共享窗（非模态、无 parent，同 §2.74 的三条规矩）。"""

    def __init__(self, app, palette: Optional[Palette] = None,
                 peer_ip: str = ""):
        super().__init__(None)
        self.app = app
        self.palette = palette or get_palette(_skin_of(app))
        #: ★ 1.9.0（用户 2026-11-19）：非空 = **单对端模式**。
        #: 从聊天窗的「共享文件」、或联系人右键进来就是这个模式：表里只列这个人
        #: 的共享，本机那几行不要（原版那两个窗本来就是分开的 —— 主界面那颗
        #: 是"所有无密码保护的共享文件"，聊天窗那颗是"看这个人的共享"）。
        self.peer = str(peer_ip or "").strip()
        #: 首次显示时把「名称」列补满视口（只补一次，之后用户拖过就别再动）
        self._fitted = False
        #: 状态栏现在显示的是不是"空表提示"（见 :meth:`_recompute`）
        self._empty_hint = False
        #: 正在等应答的对端 ``{ip: 请求时刻}``（用来判"3 秒没动静"）
        self._asked: dict[str, float] = {}
        #: 这一轮请求里**已经弹过密码框**的对端（§2.85）。
        #: ★ 为什么要记：一次「要清单」会同时发两条通道（本版 ``0x7E`` + 原版
        #: ``0x94``），对方设了密码就**两条都回"要密码"** —— 不拦一下，用户会
        #: 被连弹两个一模一样的密码框。点「刷新」/从聊天窗进来时清空，
        #: 用户主动操作一次就该有机会重新输。
        self._pwd_prompted: set[str] = set()
        #: 刚**交过密码**对端 ``{ip: 时间}``（1.6.9）。
        #: ★ 为什么要记：一次「要清单」发三条通道，对方的应答是一串；
        #: 用户输完密码时，**上一批**里那两条"要密码"可能还在路上。不认一下就
        #: 会把刚写好的"正在等列表"盖成"需要密码"（甚至再弹一次框），
        #: 用户看到的就是"我输对了它还说不对"。3 秒内的旧账一律不算。
        self._pwd_submitted: dict[str, float] = {}
        #: 最近一次「从聊天窗/联系人右键进来」的那个 ip —— 用户点「输入密码…」
        #: 时如果表里没选中任何行，就把密码输给这个人（§2.85 ⑫）。
        self._last_peer = ""
        #: 每个对端**一层一层走过的路** ``{ip: [节点]}``，空表 = 停在根清单。
        #: 节点形如 ``{rel, name, index, hhmm, source}`` —— 记 ``index/hhmm``
        #: 是为了"上一层"时能按原版 ``0x96`` 要回父目录（那条命令只认序号 +
        #: 时:分，不认路径的语义，序号还是**父目录那份清单里的**，早就丢了）。
        self._levels: dict[str, list[dict]] = {}
        #: ★ 1.8.42：进到某个目录里以后，表里**只显示这一家这一层**（§2.131）。
        #: ``None`` = 停在共享根、显示所有人的合集（原版那张聚合表）；
        #: ``LOCAL_IP`` = 本机共享的某一层；其它字符串 = 那个对端的某一层。
        #: 原版双击目录进去是**整张表换成那一层**，不是"换掉谁的一列、
        #: 别人的行还留着"。以前 ``_rows()`` 无条件摊平所有来源，用户看到
        #: 的就是"进了子目录，进入前的文件还赖在表里"，像没清屏一样。
        self._focus: Optional[str] = None
        #: 本机自己当前进到哪一层（空 = 根清单，也就是共享目录本身那一条）
        self._local_path = ""
        #: 本机共享清单的短缓存（见 :meth:`_local_entries`）
        self._local_cache: Optional[list] = None
        self._local_cache_path: Optional[str] = None
        self._local_stamp = 0.0
        self.setWindowTitle(TITLE_PEER if self.peer else TITLE)
        # ★ 1.8.43：原版那个聚合窗量出来是 **669×513**（含边框，2 倍图 1338×1026），
        #   内容区宽 655 —— 表宽 650。以前 900×520 宽出一大截，「名称」列
        #   比原版多 100px，逐像素一对就不像了。
        # ★ 1.9.2：单对端窗是另一个窗口，尺寸另算（_PEER_SIZE，实测 573×398）。
        self.resize(*(_PEER_SIZE if self.peer else _WINDOW_SIZE))
        self.setModal(False)

        root = QVBoxLayout(self)
        # 单对端窗四边留白 12 / 15 / 8 / 14 —— 全是原版截图量的：
        #   表格从 x=12 起、到 x=565 结束（553 宽 = 六列之和 ⇒ 左右合计 20）；
        #   表格顶边在客户区 y=15（截图 y=43 减标题栏 28）；
        #   按钮行在客户区 y=364..384 ⇒ 下留白 14（不是 6，原版底下空得更多）。
        # ★ 加这一条之前是上下各 6、表头 32px 高，整窗看着"头顶太挤、底下太空"，
        #   和原版那张 573×426 的截图叠起来差 9px。
        root.setContentsMargins(12 if self.peer else 8,
                                15 if self.peer else 8,
                                8,
                                14 if self.peer else 8)
        root.setSpacing(6)
        root.addWidget(self._build_path_bar())
        root.addWidget(self._build_table(), 1)
        root.addLayout(self._build_buttons())

        self.status = QLabel("")
        self.status.setObjectName("shareStatus")
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        self._apply_peer_mode()

        self.app.shareListChanged.connect(self._on_share_list)
        self.app.shareError.connect(self._on_share_error)
        # ★ 必须是**绑定方法**，不能是 lambda：窗口关掉后 `_on_share_window_closed`
        # 会 `deleteLater()` 把这个 QDialog 的 C++ 对象删掉，而 lambda 没有接收者
        # 对象可依附，PySide 不会自动断开 —— 之后每次 peersChanged（在线状态每
        # 20 秒扫一次）都调进来碰已删除的控件，日志里就是一片
        # `Internal C++ object already deleted`（1.6.2 实测刷屏）。
        self.app.peersChanged.connect(self._on_peers_changed)
        self._recompute()

    def _alive(self) -> bool:
        """底层 C++ 控件还在不在 —— 窗口关掉之后仍可能收到信号。"""
        holders = [
            getattr(self, name, None) for name in ("path_label", "table", "status")
        ]
        if any(widget is None for widget in holders):
            return False
        try:
            return all(isValid(widget) for widget in holders)
        except RuntimeError:            # pragma: no cover - 极端时序
            return False

    def _on_peers_changed(self) -> None:
        if self._alive():
            self._recompute()

    # ------------------------------------------------------------------
    # 单对端模式（1.9.0）
    # ------------------------------------------------------------------

    def _apply_peer_mode(self) -> None:
        """把窗口调成"只看这一个人"的形态（原版那个「文件共享」窗）。

        逐条都是对着用户那张原版截图量出来的（§2.137）：

          1. 表里**不列本机**共享的条目 —— 这一条最容易错，因为聚合窗是
             "本机排最前"的；
          2. 「来自于」那一列**列还在、表头空、每行也空**（实测该列 0 个暗像素，
             且 x=515 处仍有竖网格线 ⇒ 它是一条 49px 的空列，不是没有）；
          3. 底部只有 6 颗按钮：「设置我的共享文件」和「输入密码…」藏掉，
             多一颗「下载并退出」，全部固定宽、高 21、**摊开摆满整行**；
          4. **没有常驻状态行** —— 原版那张窗口底部就是按钮，按钮下面什么都没有。
        """
        if not self.peer:
            return
        # ★ 不 setColumnHidden：列留着，只把表头文字清空（见上面第 2 条）
        self.table.setHorizontalHeaderItem(COLUMN_SOURCE, QTableWidgetItem(""))
        # ★ 表头高 19：原版截图 y=43..62（客户区 15..34），我们默认的
        #   `QHeaderView::section { padding: 6px }` 量出来是 **32px**，
        #   一眼就比原版厚一截，还把整张表往下推 13px。
        #   ⚠️ 光 `setFixedHeight(19)` 会把表头**文字上下截掉**（19px 里
        #   还要塞 QSS 那上下各 6px 的 padding），所以必须同时把本窗表头的
        #   padding 压到 1px —— 顺序同按钮：先换 padding，再 setFixedHeight。
        #   只写 padding，颜色/底线仍然走皮肤（Qt 样式表按属性级联）。
        header = self.table.horizontalHeader()
        header.setStyleSheet("QHeaderView::section { padding: 1px 6px; }")
        header.setFixedHeight(_PEER_HEADER_HEIGHT)
        self.mine_btn.setVisible(False)
        self.pwd_btn.setVisible(False)
        self.download_exit_btn.setVisible(True)
        # 实测：按钮高 21、六颗固定宽；QSS 默认的 padding 是 6px 14px，
        # 21px 高度放不下，所以这几颗单独压一下内边距（颜色仍走皮肤 QSS）。
        for widget in (self.select_all_btn, self.select_none_btn,
                       self.refresh_btn, self.get_btn,
                       self.download_exit_btn, self.close_btn):
            width = _PEER_BUTTON_WIDTH.get(widget.text())
            if width:
                widget.setMinimumWidth(width)
            # ★ 顺序不能反：先换 padding 再 setFixedHeight。反过来的话
            #   `setStyleSheet` 会重新 polish 一次，QSS 里的
            #   `min-height: 18px` + 上下各 6px padding 又把高度顶回 22。
            widget.setStyleSheet("padding: 1px 4px;")
            widget.setFixedHeight(_PEER_BUTTON_HEIGHT)
        self._relayout_buttons()
        # 原版这扇窗没有状态行；真有事要说时 :meth:`_show_status` 再让它冒出来
        self.status.setVisible(False)
        self.status.setVisible(bool(self.status.text()))
        self._last_peer = self.peer

    def _show_status(self, text: str, *, info: bool = False) -> None:
        """写底部那行状态。

        ★ 1.9.2：单对端窗照原版**不留常驻状态行** —— 原版那张截图底部就是
        按钮，按钮下面什么都没有。所以：

          * ``info=True``（"共 N 项"/"他共享了 N 项"/"正在问…" 这类进度性的话）
            在单对端窗里**直接不显示**（表里有几行一眼就看见了）；
          * 其余（报错、要密码、不在线、"这一层是空的"这类**不看会误判**的话）
            照旧显示 —— 否则用户根本不知道发生了什么。
        """
        self.status.setText(text)
        if self.peer:
            self.status.setVisible(bool(text) and not info)

    def _fit_name_column(self) -> None:
        """把「名称」列补满视口 —— 只补一次（**聚合窗专用**）。

        列宽全部改成可拖之后，名称列不再 ``Stretch``，第一次显示会留一条
        空白或者多一条滚动条。这里按"视口宽 - 其余可见列"算一次；之后用户
        自己拖过就别再动（``_fitted`` 守住），否则每次 resize 都把人的手感抹掉。

        ★ 1.9.2：单对端窗**不补** —— 那扇窗的列宽是原版截图逐像素量的定值
        （171/60/90/120/59/49），补满反而把「名称」撑宽、和原版对不上。
        """
        if self.peer:
            return
        others = sum(
            self.table.columnWidth(index)
            for index in range(1, self.table.columnCount())
            if not self.table.isColumnHidden(index)
        )
        avail = self.table.viewport().width() - others
        if avail >= 60:
            self.table.setColumnWidth(0, avail)

    def showEvent(self, event) -> None:            # noqa: N802 - Qt 命名
        super().showEvent(event)
        if not self._fitted:
            self._fitted = True
            self._fit_name_column()

    def _download_and_exit(self) -> None:
        """原版那颗「下载并退出」：选中的都发出去，然后关窗。"""
        if not self._selected_keys():
            self._show_status("您还没有选择要下载的文件呢")
            return
        self.download_selected()
        self.close()

    # ------------------------------------------------------------------
    # 界面
    # ------------------------------------------------------------------

    def _build_path_bar(self) -> QWidget:
        """表头上面那一条「当前位置」。

        ★ 原版没有这一条 —— 它是我们**把共享做成可下去的树**之后补的。
        1.6.5 这里还挂过一颗「上一层」按钮，用户否掉了（"不要上一层按钮，
        应在双击文件夹进去后第一行显示 `..` 文件夹，双击后回到上层"），
        所以现在只剩这行说明文字，回退靠表里第一行那个 `..`。
        """
        bar = QWidget()
        row = QHBoxLayout(bar)
        row.setContentsMargins(2, 0, 2, 0)
        row.setSpacing(6)
        self.path_label = QLabel("")
        self.path_label.setObjectName("sharePath")
        self.path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        row.addWidget(self.path_label, 1)
        # ★ 1.8.43（§2.133）：原版**没有**这一条，它只在"进到某个目录里"时才有
        #   信息量。停在共享根时把它整条藏掉 —— 原版那张图上方是直接顶到表头的，
        #   多一行「当前位置：共享根目录…」在逐像素对照里非常扎眼。
        self.path_bar = bar
        bar.setVisible(False)
        return bar

    def _build_table(self) -> QWidget:
        # ★ 1.9.2：换成自己画网格线的子类（原因见 :class:`ShareTable` 的注释）
        self.table = ShareTable(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(list(COLUMNS))
        # 多选：原版有「全选」「全不选」两颗按钮，说明它就是多选的
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        # ★ 1.8.43（§2.133）：原版是**固定 17px 单行**（2 倍图量出 34px 行距），
        #   名字再长也用省略号截断、不折行。
        # ★★ 顺序不能反：``QHeaderView`` 的 ``minimumSectionSize`` 默认是 23
        #   （按字体算的），先把默认行高设成 17 会被它夹回 23 —— 实测
        #   ``setDefaultSectionSize(17)`` 之后 ``rowHeight()`` 还是 23。必须先
        #   把最小值放开，再设默认值。
        self.table.setWordWrap(False)
        self.table.verticalHeader().setMinimumSectionSize(1)
        self.table.verticalHeader().setDefaultSectionSize(_ROW_HEIGHT)
        self.table.setIconSize(QSize(_ICON_SIZE, _ICON_SIZE))
        self.table.setAlternatingRowColors(True)
        header = self.table.horizontalHeader()
        # ★ 1.8.43：表头六个字全部**左对齐**（原版截图里连「来自于」也贴着列的
        #   左边界；不显式设的话 Qt 会按默认对齐把某些表头摆到中间）
        header.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        # ★ 1.9.0（用户 2026-11-19）：**六列全部可拖**，和原版那张 QTableWidget
        #   一样。以前名称列是 ``Stretch`` —— 它会把多余/不足的宽度全吃掉，
        #   用户把别的列拉宽时永远顶不到视口边界，横向滚动条也就永远不出来。
        #   现在全部 ``Interactive``，宽度不够时按 ``ScrollBarAsNeeded`` 出滚动条。
        # ★ 1.9.2：单对端窗的最后那条**空列**是"伸缩列"（原版也是）——
        #   条目多到出现纵向滚动条时，视口会窄 15px，让空列吃掉这 15px，
        #   否则横向滚动条会跟着冒出来（一打开就是两条滚动条，很难看）。
        #   视口正好 553 时它自然等于 50（= 553 - 前五列之和）。
        #   ★★ 千万别用 ``setStretchLastSection(True)`` 来做这件事 ——
        #   它会**把 Stretch 模式顶掉**（实测：两者同时开，第 6 列固定成
        #   默认列宽 100、表头 length 603 > 视口 551，横向滚动条照旧冒出来）。
        #   只要给第 6 列单独设 ``Stretch`` 模式、不设 stretchLastSection，
        #   就是 48 = 551 - 503，一条滚动条都没有。
        # ★ 1.9.2：网格线**自己画**（ShareTable.paintEvent），Qt 那套会被 QSS
        #   的 item 背景盖掉 —— 留着只会让个别皮肤出现双色线。
        self.table.setShowGrid(False)
        if self.peer:
            widths = _COLUMN_WIDTHS_PEER
        else:
            widths = _COLUMN_WIDTHS
        for index in range(len(COLUMNS)):
            if self.peer and index == COLUMN_SOURCE:
                # 单对端窗第 6 列整条交给伸缩（见上面那段注释）
                header.setSectionResizeMode(index, QHeaderView.Stretch)
                continue
            header.setSectionResizeMode(index, QHeaderView.Interactive)
            self.table.setColumnWidth(
                index, widths[index] if index in widths
                else (_NAME_WIDTH if index == 0 else widths.get(index, 90))
            )
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.table.itemDoubleClicked.connect(self._on_double_click)
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        # ★ 1.8.43：原版名称列每行前面有个方框。这里让「勾选」和「选中」等价
        #   （原版文件共享窗的「下载/全选」按勾选走；我们的下载逻辑按选中行走，
        #   两者同步之后，用户勾了再点下载不会出现"勾了没反应"）。
        self.table.itemChanged.connect(self._on_item_changed)
        # 右键：取消共享（用户 2026-10-27："突然发现没有取消共享的地方"）
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_context_menu)
        self.table.setToolTip(
            tr("双击文件夹进去看明细，双击文件下载；"
            "右键可以取消共享自己共享出去的条目")
        )
        return self.table

    def _build_buttons(self) -> QHBoxLayout:
        """底部按钮排 —— 顺序照原版截图：**设置我的共享文件在最左**。

        ★ 1.8.43（§2.133）：原版那一排从左到右是::

            设置我的共享文件 │ 全选 │ 全不选 │ 刷新 │ 下载 │ …… │ 退出

        「设置我的共享文件」是**第一颗**，不是最后一颗（以前按"设置类按钮放后面"
        的习惯排的，和原版正好反过来）。

        「输入密码…」是我们自己加的（原版没有，它靠弹框），所以只能插在原版那
        五颗之外 —— 放在「下载」后面，不打断原版那一段的相对次序。
        """
        row = QHBoxLayout()
        row.setSpacing(6)
        self._btn_row = row

        # ★ 原版左起第 1 颗
        self.mine_btn = QPushButton(tr("设置我的共享文件"))
        self.mine_btn.clicked.connect(self.open_my_settings)

        self.select_all_btn = QPushButton(tr("全选"))
        self.select_all_btn.clicked.connect(self.select_all)

        self.select_none_btn = QPushButton(tr("全不选"))
        self.select_none_btn.clicked.connect(self.select_none)

        self.refresh_btn = QPushButton(tr("刷新"))
        self.refresh_btn.clicked.connect(self.refresh)

        self.get_btn = QPushButton(tr("下载"))
        self.get_btn.setEnabled(False)
        self.get_btn.clicked.connect(self.download_selected)

        # ★ 1.6.8 新增（原版没有这颗）：**手动输入对方共享密码**的入口（§2.85 ⑫）。
        #   原版那张表是"谁都能看"的公开清单，对方设了密码的条目要另一条命令
        #   才拿得到；用户实测「对方既有要密码的也有不要密码的资源时，没有地方
        #   让我输入密码」——只有弹出对话框那一条路，关掉就再也没机会了。
        #   所以必须有一个**总在那儿**的地方。
        #   ★ 1.9.2：单对端窗（从聊天窗点开的那扇）里**藏掉** —— 原版那张
        #   截图底部只有 6 颗按钮，没有这颗。
        self.pwd_btn = QPushButton(tr("输入密码…"))
        self.pwd_btn.setToolTip(
            tr("对方的共享设了密码时，在这里输一次；输过之后他那份清单就会拉下来")
        )
        self.pwd_btn.clicked.connect(self.ask_password)

        # ★ 1.9.0：原版那个「文件共享」窗在「下载」之后还有一颗「下载并退出」。
        #   只在单对端模式出现 —— 主界面那个窗是"逛一圈看看大家都有什么"，
        #   下完就关不合适；从聊天窗点进来才是"我就要这一个文件"。
        self.download_exit_btn = QPushButton(tr("下载并退出"))
        self.download_exit_btn.setToolTip(tr("下载选中的文件，然后关掉这个窗口"))
        self.download_exit_btn.clicked.connect(self._download_and_exit)

        # 原版这颗就叫「退出」，不是「关闭」（`feiq.exe` 0x1145680 一带）
        self.close_btn = QPushButton(tr("退出"))
        self.close_btn.clicked.connect(self.close)

        # ★ 1.9.2：按钮**不再直接 addWidget**，而是登记成"规格表"由
        #   :meth:`_relayout_buttons` 按形态排 —— 两种形态的排法不一样
        #   （聚合窗左边一坨 + 右边「退出」；单对端窗 6 颗摊开摆满整行）。
        self._btn_row = row
        self._btn_specs = [
            (self.mine_btn, "peer_hidden"),
            (self.select_all_btn, ""),
            (self.select_none_btn, ""),
            (self.refresh_btn, ""),
            (self.get_btn, ""),
            (self.pwd_btn, "peer_hidden"),
            (self.download_exit_btn, "peer_only"),
            (self.close_btn, ""),
        ]
        self._relayout_buttons()
        return row

    def _relayout_buttons(self) -> None:
        """按当前形态重排底部那排按钮（可重复调用，重复调用不会丢控件）。

        ★ 1.9.2 两种排法（都是对着原版截图量的）：

          * **聚合窗**：左边一坨（设置我的共享文件 / 全选 / 全不选 / 刷新 /
            下载 / 输入密码…），一大段空白之后是「退出」—— 也就是最后
            那颗靠右；
          * **单对端窗**：6 颗**摊开摆满整行**，每两颗之间约 25px
            （实测按钮左边 x = 11 / 105 / 195 / 282 / 374 / 489）。
        """
        row = getattr(self, "_btn_row", None)
        if row is None:
            return
        # 只摘布局项、不删控件：控件仍归本窗口，重新 addWidget 即可
        while row.count():
            row.takeAt(0)
        visible: list[QPushButton] = []
        for widget, flag in self._btn_specs:
            if flag == "peer_hidden" and self.peer:
                widget.hide()
                continue
            if flag == "peer_only" and not self.peer:
                widget.hide()
                continue
            widget.show()
            visible.append(widget)
        for index, widget in enumerate(visible):
            if index and self.peer:
                # 单对端窗：两颗之间摊一段，整行摆满
                row.addStretch(1)
            row.addWidget(widget)
        if not self.peer:
            # 聚合窗：所有按钮挤左边，**在「退出」之前**插一段空白
            row.insertStretch(row.count() - 1, 1)

    # ------------------------------------------------------------------
    # 数据
    # ------------------------------------------------------------------

    def _rows(self) -> list[dict]:
        """把清单摊平成一张表（**本机自己的排最前**，其余按名称排）。

        ★ 本机自己共享的也要列出来 —— 原版就是这么干的（它的窗口里，
        `来自于` 是自己名字的那几行就是本机共享）。用户点名要求：
        "我自己应该也能看到我共享的 soft 目录"。

        ★ 只要有人（含本机）已经进到某个目录里，就**在表头第一行放一个 ``..``**
        （用户 2026-10-27 点名要，取代原来那颗「上一层」按钮），双击它退一层。

        ★★ 1.8.42：**进了目录就只列"当前那一家"的这一层**（§2.131）。
        以前无条件把本机 + 每个对端各摊一段，于是双击 ``soft`` 进去之后，
        别人（以及本机根层）那几行还留在下面 —— 用户报的正是
        "进入子目录似乎不会清屏，还会显示进入前的其他文件或目录"。
        聚合只在**共享根**做；退回根层（双击 ``..`` 到底 / 点「刷新」）
        才恢复成所有人的合集。
        """
        engine = self.app.engine
        if self.peer:
            # ★ 1.9.0：单对端模式 —— 只在**这一个对端**的范围里做聚合，
            #   本机那几行和别人的清单一律不进表（原版那两扇窗是分开的）。
            inside = [self.peer] if self._levels.get(self.peer) else []
            focus: Optional[str] = self.peer if inside else None
        else:
            inside = self._inside()
            focus = self._focus
            # 层级可能被「刷新」/密码流程从外面清掉，别让表里只剩一个孤零零的 ..
            if focus is not None and focus not in inside:
                focus = None
        rows: list[dict] = []
        if inside:
            rows.append({
                "name": UP_NAME,
                "dir": True,
                "size": 0,
                "mtime": 0,
                "downloads": 0,
                "ip": LOCAL_IP,
                "who": "",
                "source": UP_SOURCE,
            })
        if self.peer:
            # 单对端：根层与它自己下面的任意一层，都只取这一家的清单
            who = _peer_from_text(self.app, self.peer)
            for entry in engine.share_list_of(self.peer):
                if str(entry.get("name") or "").strip() in (".", ".."):
                    continue
                item = dict(entry)
                item["ip"] = self.peer
                item["who"] = who
                rows.append(item)
        elif focus is None or focus == LOCAL_IP:
            for entry in self._local_entries():
                item = dict(entry)
                item["ip"] = LOCAL_IP          # 空串：本机条目没有对端
                item["who"] = self._local_who()
                item["source"] = "local"
                rows.append(item)
        if not self.peer and focus is None:
            # 共享根：所有在线好友的清单一起摊平（原版就是这个样子）
            for ip in sorted(engine.share_lists() or {}):
                who = _peer_from_text(self.app, ip)
                for entry in engine.share_list_of(ip):
                    # ★ 1.8.43：``.`` / ``..`` 只由界面画，对端回报的一律不上表
                    if str(entry.get("name") or "").strip() in (".", ".."):
                        continue
                    item = dict(entry)
                    item["ip"] = ip
                    item["who"] = who
                    rows.append(item)
        elif not self.peer and focus != LOCAL_IP:
            # 已经在这个对端的目录里：只列它回的**这一层**
            who = _peer_from_text(self.app, focus)
            for entry in engine.share_list_of(focus):
                if str(entry.get("name") or "").strip() in (".", ".."):
                    continue
                item = dict(entry)
                item["ip"] = focus
                item["who"] = who
                rows.append(item)
        rows.sort(
            key=lambda r: (
                0 if r.get("ip") == LOCAL_IP else 1,
                0 if r.get("source") == UP_SOURCE else 1,
                str(r.get("who") or ""),
                str(r.get("name") or "").lower(),
            )
        )
        return rows

    def _local_who(self) -> str:
        """「来自于」列里给本机写什么 —— 原版写的是自己的用户名。

        §2.113：昵称留空时原版显示的是系统登录名，不是空白。
        """
        name = str(
            getattr(self.app.settings, "display_name", "")
            or getattr(self.app.settings, "user_name", "")
        ).strip()
        return tr('{0}（本机）').format(name) if name else tr("本机")

    def _local_entries(self) -> list:
        """本机共享的清单（带 5 秒缓存）—— 根层就是**共享目录本身那一条**。

        ★ 为什么缓存：``share_entries()`` 要给目录递归算总大小
        （原版「大小」列就要这个数）。用户的 ``D:\\soft`` 几百 MB、算一遍
        要 0.1 秒以上；而 ``_recompute()`` 是每次在线状态变化、每次收到清单
        都会跑的 —— 不缓存的话界面每 20 秒卡一下。改共享设置时由
        :meth:`refresh_local` 立刻失效。
        """
        now = time.time()
        fresh = (
            self._local_cache is not None
            and now - self._local_stamp <= LOCAL_TTL_S
            and self._local_cache_path == self._local_path
        )
        if not fresh:
            engine = self.app.engine
            if self._local_path:
                self._local_cache = list(engine.share_children(self._local_path))
            else:
                self._local_cache = list(engine.share_entries())
            self._local_cache_path = self._local_path
            self._local_stamp = now
        return self._local_cache

    def refresh_local(self) -> None:
        """丢掉本机清单缓存（改完共享设置、点「刷新」、进出目录时调用）。"""
        self._local_cache = None
        self._local_cache_path = None
        self._local_stamp = 0.0

    # ---- 当前在谁的第几层 ----

    def _current_rel(self, ip: str) -> str:
        """某个对端当前停在的相对路径（空 = 停在根清单那一条）。"""
        stack = self._levels.get(ip) or []
        return str(stack[-1].get("rel") or "") if stack else ""

    def _inside(self) -> list[str]:
        """所有**已经进到目录里**的来源（``""`` 代表本机自己）。"""
        spots: list[str] = []
        if self._local_path:
            spots.append(LOCAL_IP)
        for ip, stack in self._levels.items():
            if stack:
                spots.append(ip)
        return spots

    def _location_text(self) -> str:
        """「当前位置」那一行的文字。"""
        parts: list[str] = []
        if self._local_path:
            parts.append(tr('本机 · {0}').format(_show_rel(self._local_path)))
        for ip in sorted(self._levels):
            rel = self._current_rel(ip)
            if rel:
                parts.append(f"{_peer_name(self.app, ip)} · {_show_rel(rel)}")
        if not parts:
            return "当前位置：共享根目录（双击「文件夹」那一行进去看明细）"
        return "当前位置：" + "；".join(parts)

    def _update_path_label(self) -> None:
        if not self._alive():
            return
        self.path_label.setText(self._location_text())
        # 停在共享根 ⇒ 这一条没有信息量（原版也不画它），整条藏起来让表头顶上去
        bar = getattr(self, "path_bar", None)
        if bar is not None:
            try:
                bar.setVisible(bool(self._inside()))
            except RuntimeError:                     # pragma: no cover - 极端时序
                pass

    def _recompute(self) -> None:
        """重画整张表。

        ★ 必须 ``setRowCount(0)`` 再逐行插 —— ``setRowCount`` 变小**不会清掉
        已有 item**，行数不变而数据变少时旧内容会留在屏幕上（§2.66 同类坑）。
        """
        if not self._alive():
            return
        rows = self._rows()
        keep = self._selected_keys()
        # ★ 1.8.43：重建期间屏蔽信号 —— 每插一行、每设一次复选框都会发
        #   itemChanged/selectionChanged，放开就会在重建过程中反复联动。
        self.table.blockSignals(True)
        try:
            self.table.setRowCount(0)
            for row_data in rows:
                self._append_row(row_data)
        finally:
            self.table.blockSignals(False)
        self._restore_selection(keep)
        self._sync_checks()
        self._update_buttons()
        self._update_path_label()
        if not rows:
            if self._inside():
                self._show_status(tr('{0} —— 这一层是空的').format(self._location_text()))
            elif self.peer:
                self._show_status(
                    tr('{0} 那边没有共享文件（或者他关了共享）—— 点「刷新」再问一次').format(_peer_name(self.app, self.peer))
                )
            else:
                self._show_status(
                    "还没有任何共享文件 —— 点「刷新」问一遍在线好友；"
                    "或者点「设置我的共享文件」把本机某个目录共享出去"
                )
            # ★ 1.9.0：记住"现在显示的是空表提示"。收了清单以后要靠它判断
            #   该把这句话换掉 —— 以前比对的是文案前缀，单对端模式换了个说法
            #   就漏了，于是表里明明有行、状态栏还写着"那边没有共享文件"。
            self._empty_hint = True
        elif self._empty_hint:
            # ★ 1.8.43：重开窗口时引擎里可能还留着上一轮的清单 —— 表里已经有行，
            #   状态栏却还挂着空表提示，自相矛盾。给一句中性的合计。
            self._empty_hint = False
            self._show_status(tr('共 {0} 项').format(len(rows)), info=True)

    def _append_row(self, entry: dict) -> None:
        row = self.table.rowCount()
        self.table.insertRow(row)
        name = str(entry.get("name") or "")
        is_dir = bool(entry.get("dir"))
        is_up = str(entry.get("source") or "") == UP_SOURCE
        # ``..`` 那一行照资源管理器的样子写：名字就是两个点、类型是「目录」，
        # 大小/时间/次数/来自于全部留空（它不是文件，也不属于任何人）
        # ★ 1.8.43（§2.133）：**目录名不带斜杠** —— 原版截图里是 ``PerfLogs``。
        name_item = QTableWidgetItem(UP_NAME if is_up else name)
        if not is_up:
            # 原版名称列 = **复选框 + 文件/文件夹小图标 + 名字**，三样都有。
            name_item.setIcon(_kind_icon(is_dir))
            name_item.setFlags(name_item.flags() | Qt.ItemIsUserCheckable)
            name_item.setCheckState(Qt.Unchecked)
        # 真正的名字放 UserRole：下载/双击都按它走
        name_item.setData(Qt.UserRole, name)
        name_item.setData(Qt.UserRole + 1, str(entry.get("ip") or ""))
        name_item.setData(Qt.UserRole + 2, str(entry.get("source") or ""))
        name_item.setToolTip(tr("回到上一层") if is_up else name)
        self.table.setItem(row, 0, name_item)

        # ★ 1.8.43：原版这一列写「目录」，不是「文件夹」；而且**左对齐**
        #   （截图上「目录」「文件」都贴着列的左边界）
        kind = QTableWidgetItem(tr("目录") if is_dir else tr("文件"))
        kind.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.table.setItem(row, 1, kind)

        # 大小是六列里**唯一右对齐**的（原版 ``40KB``/``2KB``/``1.8MB`` 的
        # 右边缘齐成一条线，左边参差）
        size = QTableWidgetItem("" if is_up else self._size_text(entry))
        size.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.table.setItem(row, 2, size)

        # 修改时间 / 下载次数：左对齐（原版那一列的值都从左边起头）
        stamp = QTableWidgetItem("" if is_up else self._time_text(entry))
        stamp.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.table.setItem(row, 3, stamp)

        times = QTableWidgetItem("" if is_up else str(int(entry.get("downloads") or 0)))
        times.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.table.setItem(row, 4, times)

        # ★ 1.9.2：单对端窗这条**整列留空**（列还在，宽 49）—— 原版截图里
        #   x=516..564 那一条 0 个暗像素，连表头都是空的。
        who = QTableWidgetItem("" if self.peer else str(entry.get("who") or ""))
        who.setToolTip(str(entry.get("ip") or ""))
        self.table.setItem(row, 5, who)

    @staticmethod
    def _size_text(entry: dict) -> str:
        """原版「大小」列：``40KB`` / ``1.8MB`` / ``0KB``；目录没有字节数就写「目录」。

        ★ 1.8.43（§2.133）：以前是 ``39.5 KB``（一位小数 + 空格），原版截图逐字
        读出来是 ``40KB``（KB **向上取整**、**没有空格**）。目录呢 —— 本机共享的
        目录能算出总大小（原版 ``Android`` 那行 ``1017.4MB`` 就是），对端报来的
        目录没有字节数，原版那行写的就是「目录」（``PerfLogs``）。
        两个共享窗共用 :func:`share.share_size_text`，别再各写一套。
        """
        try:
            size = int(entry.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        if entry.get("dir") and size <= 0:
            return "目录"
        return share_io.share_size_text(size)

    @staticmethod
    def _time_text(entry: dict) -> str:
        """原版条目串里就是 ``2026-10-23 23:41:16``，表里照原样显示。"""
        stamp = float(entry.get("mtime") or 0)
        if not stamp:
            return ""
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stamp))

    def _selected_keys(self) -> set[tuple[str, str]]:
        """选中的 ``(ip, 名字)``；**``..`` 那一行不算选中**（它不能下载）。"""
        keys = set()
        for index in self.table.selectionModel().selectedRows() if self.table.selectionModel() else []:
            item = self.table.item(index.row(), 0)
            if item is not None:
                keys.add((str(item.data(Qt.UserRole + 1)), str(item.data(Qt.UserRole))))
        return {
            key for key in keys
            if not (key[0] == LOCAL_IP and key[1] == UP_NAME)
        }

    def _restore_selection(self, keys: set[tuple[str, str]]) -> None:
        if not keys:
            return
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is None:
                continue
            if (str(item.data(Qt.UserRole + 1)), str(item.data(Qt.UserRole))) in keys:
                self.table.selectRow(row)

    def _on_selection_changed(self) -> None:
        self._sync_checks()
        self._update_buttons()

    def _on_item_changed(self, item) -> None:
        """点了行首那个方框 —— 让「勾选」和「选中」等价（§2.133）。

        原版名称列前面有方框，「下载/全选」按勾选走；我们的下载逻辑按选中行
        走。两套状态如果不联动，用户勾了再点「下载」就会"勾了没反应"。
        """
        if item is None or item.column() != 0:
            return
        if not (item.flags() & Qt.ItemIsUserCheckable):
            return
        model = self.table.selectionModel()
        if model is None:
            return
        flag = (
            QItemSelectionModel.Select
            if item.checkState() == Qt.Checked
            else QItemSelectionModel.Deselect
        )
        self.table.blockSignals(True)
        try:
            model.select(
                self.table.model().index(item.row(), 0),
                flag | QItemSelectionModel.Rows,
            )
        finally:
            self.table.blockSignals(False)
        self._update_buttons()

    def _sync_checks(self) -> None:
        """选中行 = 勾选行；重画/换层后把方框状态对齐（§2.133）。"""
        if not self._alive():
            return
        model = self.table.selectionModel()
        rows = {i.row() for i in model.selectedRows()} if model else set()
        self.table.blockSignals(True)
        try:
            for row in range(self.table.rowCount()):
                item = self.table.item(row, 0)
                if item is not None and (item.flags() & Qt.ItemIsUserCheckable):
                    item.setCheckState(
                        Qt.Checked if row in rows else Qt.Unchecked
                    )
        finally:
            self.table.blockSignals(False)

    def _update_buttons(self) -> None:
        has = self.table.rowCount() > 0
        self.select_all_btn.setEnabled(has)
        self.select_none_btn.setEnabled(has)
        picked = bool(self._selected_keys())
        self.get_btn.setEnabled(picked)
        self.download_exit_btn.setEnabled(picked)

    def _current_entry(self) -> Optional[dict]:
        """当前行 → ``{ip, name, source, dir}``；没有就 ``None``。"""
        row = self.table.currentRow()
        if row < 0:
            return None
        item = self.table.item(row, 0)
        if item is None:
            return None
        kind = self.table.item(row, 1)
        return {
            "ip": str(item.data(Qt.UserRole + 1) or ""),
            "name": str(item.data(Qt.UserRole) or ""),
            "source": str(item.data(Qt.UserRole + 2) or ""),
            # ★ 1.8.43：类型列现在写「目录」（原版口径），两种写法都要认
            "dir": bool(kind and kind.text() in ("目录", "文件夹")),
        }

    # ------------------------------------------------------------------
    # 动作
    # ------------------------------------------------------------------

    def select_all(self) -> None:
        self.table.selectAll()
        self._update_buttons()

    def select_none(self) -> None:
        self.table.clearSelection()
        self._update_buttons()

    def refresh(self) -> None:
        """向所有在线好友要一遍**共享根**清单（旧清单先清掉，删掉的文件不能赖着不走）。

        顺带把**本机共享**的缓存也丢掉 —— 用户点了「刷新」就是想看最新的。
        同时把所有人（含本机）都**退回根清单**：刷新是"从头再来一遍"，
        不是"在当前这一层再问一次"（那是「上一层」干的事）。
        """
        self._local_path = ""
        self._levels.clear()
        self._focus = None          # ★ 1.8.42：刷新 = 回到所有人的共享根
        self._pwd_prompted.clear()
        self._pwd_submitted.clear()
        self.refresh_local()
        peers = list(self.app.engine.service.online_peers())
        if self.peer:
            # ★ 1.9.0：单对端模式只问这一个人 —— 别人那份清单本来也不显示。
            peers = [p for p in peers if p.ip == self.peer]
        if not peers:
            self._recompute()
            if self.peer:
                self._show_status(
                    tr('{0} 不在线，看不到他的共享。').format(_peer_name(self.app, self.peer))
                )
                return
            mine = self.table.rowCount()
            self._show_status(
                "当前没有在线好友" + (tr("（下表只有你自己共享的）") if mine else "")
            )
            return
        now = time.time()
        self._asked = {}
        for peer in peers:
            self.app.engine.clear_share_list(peer.ip)
            # need_password=True：对方设了密码也要去问，否则他那份**要密码的**
            # 清单永远不会出现在表里（只有公开那份），用户也就没有输密码的时机。
            if self.app.engine.request_share_list(peer.ip, need_password=True):
                self._asked[peer.ip] = now
        self._recompute()
        self._show_status(
            tr('已向 {0} 位在线好友请求共享列表…').format(len(peers))
        )
        # 3 秒后如果一条都没回来，给一句更具体的解释（原版也一样：没开共享
        # 就什么都不回，界面上就是一张空表，不说清楚会被当成"程序坏了"）
        from PySide6.QtCore import QTimer

        QTimer.singleShot(NO_ANSWER_HINT_MS, self._hint_if_empty)

    def _hint_if_empty(self) -> None:
        if self.table.rowCount():
            return
        self._show_status(
            "没有收到任何共享文件。可能的原因：对方没开共享 / 对方的共享设了密码"
            "（选中他那一条再点「输入密码…」）/ 对方不在线 / 防火墙拦了 UDP。"
        )

    def download_selected(self) -> None:
        keys = sorted(self._selected_keys())
        if not keys:
            # 原版原文：您还没有选择要下载的文件呢
            self._show_status("您还没有选择要下载的文件呢")
            return
        started, missing, mine = 0, [], []
        for ip, name in keys:
            entry = self._entry_of(ip, name)
            if entry is None:
                continue
            if entry.get("source") == "local":
                mine.append(name)
                continue
            # 两条腿按条目的来源分（§2.84）：原版通道走 0x93，本版通道走 0x7C。
            # 走错了对方是"一声不吭"，界面上会表现为"点了没反应" —— 所以这里
            # 必须按 source 分流，不能一律用一个命令。
            if entry.get("source") == share_io.SHARE_SRC_ORIG:
                ok = self.app.engine.request_share_download(
                    ip, int(entry.get("index") or 0),
                    share_proto.hhmm_of(entry), name,
                )
            else:
                # 本版通道：子目录里的东西按名字在共享根下是找不到的，
                # 必须把"当前在哪一层"一起发过去（§2.84）。
                ok = self.app.engine.request_share_file(
                    ip, name, self._current_rel(ip)
                )
            if ok:
                started += 1
            else:
                missing.append(name)
        parts = []
        if started:
            # ★ 不自动收（1.6.4，用户要求）：跟别人直接发文件过来一样，
            # 摆进右侧接收区，由用户自己选接收 / 另存 / 拒收。
            parts.append(tr('已请对方发 {0} 项，对方发来后会提示你确认接收').format(started))
        if mine:
            parts.append(tr('{0} 项是你自己共享的，不用下载').format(len(mine)))
        if missing:
            parts.append(tr('{0} 项没发出去（对方不在线）').format(len(missing)))
        self._show_status("；".join(parts) or "什么都没做", info=True)

    def _entry_of(self, ip: str, name: str) -> Optional[dict]:
        """``(ip, 名字)`` → 那一条条目。**按当前所在的那一层找**。"""
        if ip == LOCAL_IP:
            for entry in self._local_entries():
                if str(entry.get("name") or "") == name:
                    return dict(entry, source="local")
            return None
        for entry in self.app.engine.share_list_of(ip):
            if str(entry.get("name") or "") == name:
                return entry
        return None

    def _on_double_click(self, item: QTableWidgetItem) -> None:
        """双击一行：**目录进去看明细，文件开始下载**。

        这是用户 2026-10-27 点名的行为（§2.84）::

            我共享了 d:\\soft 文件夹，那么其他人看到的共享就应该只是 soft
            文件夹，双击进去可以看明细，可以选择里面的一个或多个文件或
            文件夹下载，而不是直接看到 soft 里面的全部明细内容。
            包括我自己看到的也要求一样。

        三条通道各有各的"进目录"命令：

        * 本机  —— 本地直接列（``share_children``），不发报文；
        * 本版  —— 私有 ``0x7E`` 带路径（:meth:`Engine.request_share_dir`）；
        * 原版  —— ``0x96`` 序号 + HH:MM + ``\\路径``（:meth:`Engine.request_share_open_dir`）。

        进去之前都要 ``clear_share_list(ip)``：对端回的是**那一层**的清单，
        不先清就会和上一层的条目混在一张表里（分不清层级）。
        """
        head = self.table.item(item.row(), 0)
        if head is None:
            return
        name = str(head.data(Qt.UserRole) or "")
        ip = str(head.data(Qt.UserRole + 1) or "")
        source = str(head.data(Qt.UserRole + 2) or "")
        if source == UP_SOURCE:
            # 第一行那个 ``..``：退一层（跟资源管理器里双击 ``..`` 一个意思）
            self.go_up()
            return
        kind = self.table.item(item.row(), 1)
        is_dir = bool(kind and kind.text() in ("目录", "文件夹"))
        if not is_dir:
            # 文件：本机的直接打开，别人的走下载（等于选中它再点「下载」）
            if source == "local":
                self._open_local(name)
                return
            self.table.clearSelection()
            self.table.selectRow(item.row())
            self.download_selected()
            return
        if source == "local":
            self._enter_local(name)
            return
        self._enter_remote(ip, source, name)

    # ---- 进目录 / 回上一层 ----

    def _enter_local(self, name: str) -> None:
        """本机共享里双击一个目录 → 就在这张表里往下走一层。"""
        top = self._local_path or ""
        rel = name if not top else f"{top}\\{name}"
        self._local_path = rel
        self._focus = LOCAL_IP          # ★ 1.8.42：这一层只显示本机这一家
        self.refresh_local()
        self.table.clearSelection()
        self._recompute()
        self._show_status(
            tr('本机共享的「{0}」—— 这里是它里面的内容；双击第一行的「..」回到上层').format(_show_rel(rel))
        )

    def _enter_remote(self, ip: str, source: str, name: str) -> None:
        """对端共享里双击一个目录 → 请它回**该目录下一层**的清单。"""
        entry = self._entry_of(ip, name) or {}
        parent = self._current_rel(ip)
        rel = name if not parent else f"{parent}\\{name}"
        node = {
            "rel": rel,
            "name": name,
            "index": int(entry.get("index") or 0),
            "hhmm": share_proto.hhmm_of(entry),
            "source": source,
        }
        self.app.engine.clear_share_list(ip)
        self._levels.setdefault(ip, []).append(node)
        self._focus = ip                # ★ 1.8.42：这一层只显示这一家
        if not self._ask_level(ip, node):
            self._levels[ip].pop()
            if not self._levels[ip]:
                self._levels.pop(ip, None)
            self._focus = None          # 没问成 ⇒ 退回根层那张聚合表
            self._recompute()
            self._show_status("对方不在线，没能打开这个目录")
            return
        self._asked[ip] = time.time()
        self.table.clearSelection()
        self._recompute()
        who = _peer_name(self.app, ip)
        self._show_status(
            tr('已请 {0} 打开「{1}」，表里换成了它里面的内容；双击第一行的「..」回到上层').format(who, _show_rel(rel))
        )

    def _ask_level(self, ip: str, node: dict) -> bool:
        """请对端回 ``node['rel']`` 这一层；按它当初是从哪条通道来的选命令。"""
        engine = self.app.engine
        if str(node.get("source") or "") == share_io.SHARE_SRC_ORIG:
            return engine.request_share_open_dir(
                ip, int(node.get("index") or 0),
                str(node.get("hhmm") or ""), str(node.get("rel") or ""),
            )
        return engine.request_share_dir(ip, str(node.get("rel") or ""))

    def _ask_root(self, ip: str) -> bool:
        """请对端回共享根清单（三条通道一起问，对端认哪条算哪条）。

        ★ 1.6.8 起**连"要密码那一路"（原版 ``0x90``）一起问**：对方设了密码时，
        ``0x94`` 只会给出**不要密码**的那些资源，要密码的条目只有 ``0x90`` 才拿
        得回来（拿回来的是 ``Error:Input Password!``，界面据此弹密码框）。
        以前只在用户点过「输入密码」之后才发 ``0x90`` —— 可"没发 0x90 → 收不到
        错误 → 不弹框 → 用户没地方输密码"，正是用户报的那个死结（§2.85 ⑫）。
        """
        return bool(self.app.engine.request_share_list(ip, need_password=True))

    def go_up(self) -> None:
        """「上一层」：每个进到目录里的来源各退一层（已各自请求刷新）。

        停在根上的来源**不动** —— 在一张聚合表里，"上一层"退的是层级，
        不是把某个人的清单清空。

        ★ 1.8.42：退到底（谁都不在目录里了）就清掉 ``_focus``，
        把表恢复成"所有人的共享根清单"那张合集（§2.131）。
        """
        if not self._inside():
            if self._focus is not None:
                self._focus = None
                self._recompute()
            return
        if self._local_path:
            self._local_path = _parent_rel(self._local_path)
            self.refresh_local()
        waiting = 0
        for ip in list(self._levels):
            stack = self._levels[ip]
            if not stack:
                self._levels.pop(ip, None)
                continue
            stack.pop()
            self.app.engine.clear_share_list(ip)
            if stack:
                if not self._ask_level(ip, stack[-1]):
                    stack.pop()          # 对端没了，退到更上一层
                    self._ask_root(ip)
            else:
                self._ask_root(ip)
            self._asked[ip] = time.time()
            waiting += 1
        if not self._inside():
            self._focus = None
        self.table.clearSelection()
        self._recompute()
        self._show_status(
            self._location_text()
            + (tr('（已向 {0} 位好友重新请求这一层）').format(waiting) if waiting else "")
        )

    def _open_local(self, name: str) -> None:
        """双击本机共享里的**文件** → 在资源管理器里打开它所在的那一层。

        目录不再走这里 —— 双击目录/文件夹是"进去看明细"（:meth:`_enter_local`）。
        """
        rel = f"{self._local_path}\\{name}" if self._local_path else name
        path = self.app.engine.share_path(rel)
        if not path:
            self._show_status(tr('「{0}」已经不在共享目录里了').format(name))
            self.refresh_local()
            self._recompute()
            return
        target = path if os.path.isdir(path) else os.path.dirname(path)
        opened = QDesktopServices.openUrl(QUrl.fromLocalFile(target))
        self._show_status(
            tr('已打开「{0}」').format(name) if opened else tr('打不开「{0}」（系统拒绝了）').format(name)
        )

    # ---- 取消共享 ----

    def _share_items_raw(self) -> list[str]:
        """当前共享清单的**原始值**（含暂时不存在的路径）。

        ★ 改清单不能拿 :meth:`Engine.share_items` 的结果去改：那个会过滤掉
        "文件被临时挪走/网盘没挂载"的条目，写回去就把人家悄悄丢了。
        """
        raw = [
            str(p or "").strip()
            for p in (getattr(self.app.settings, "share_items", None) or [])
        ]
        items = [p for p in raw if p]
        if not items:
            legacy = str(getattr(self.app.settings, "share_dir", "") or "").strip()
            items = [legacy] if legacy else []
        return items

    def _apply_share_items(self, items: list[str]) -> None:
        """把新清单写进配置，并让界面立刻反映出来。"""
        self.app.update_settings(share_items=list(items), share_dir="")
        self._local_path = ""
        self.refresh_local()
        self._recompute()

    def cancel_share(self, name: str) -> bool:
        """取消共享**某一个**条目（按对外显示的名字找）。"""
        items = self._share_items_raw()
        keep = [
            item for item in items
            if os.path.basename(os.path.normpath(item)).lower() != (name or "").lower()
        ]
        if len(keep) == len(items):
            self._show_status(tr('「{0}」不在你的共享清单里').format(name))
            return False
        self._apply_share_items(keep)
        self._show_status(
            tr('已取消共享「{0}」').format(name)
            + (tr('，还剩 {0} 项').format(len(keep)) if keep else tr("，现在你没有共享任何东西"))
        )
        return True

    def cancel_all_share(self) -> None:
        """取消**全部**共享（清单清空 + 关闭共享开关）。"""
        self.app.update_settings(share_items=[], share_dir="", share_enabled=False)
        self._local_path = ""
        self.refresh_local()
        self._recompute()
        self._show_status("已取消全部共享 —— 别人（和你自己）都看不到你的共享了")

    def _menu_for_row(self, row: int) -> QMenu:
        """右键菜单（``row < 0`` = 点在空白处）。

        单独拆出来是为了能测：`exec()` 会阻塞，测试只读菜单项。
        """
        menu = QMenu(self)
        entry = None
        if row >= 0:
            item = self.table.item(row, 0)
            if item is not None:
                entry = {
                    "name": str(item.data(Qt.UserRole) or ""),
                    "ip": str(item.data(Qt.UserRole + 1) or ""),
                    "source": str(item.data(Qt.UserRole + 2) or ""),
                }
        # 别人那一行：给他输一次密码（§2.85 ⑫）—— 表里只看到公开那部分时，
        # 右键这一行就能补输，不用先去猜"该找谁"。
        if (
            entry is not None
            and entry.get("ip")
            and entry.get("source") not in ("local", UP_SOURCE)
        ):
            target = entry["ip"]
            ask = menu.addAction(tr('输入 {0} 的共享密码…').format(_peer_name(self.app, target)))
            ask.triggered.connect(
                lambda _checked=False, ip=target: self._prompt_password(ip)
            )
            menu.addSeparator()
        if (
            entry is not None
            and entry.get("source") == "local"
            and entry.get("name")
            and entry["name"] != UP_NAME
        ):
            name = entry["name"]
            action = menu.addAction(tr('取消共享「{0}」').format(name))
            action.triggered.connect(
                lambda _checked=False, n=name: self.cancel_share(n)
            )
            menu.addSeparator()
        if self._share_items_raw():
            stop_all = menu.addAction(tr("取消全部共享"))
            stop_all.triggered.connect(lambda _checked=False: self.cancel_all_share())
            menu.addSeparator()
        settings_action = menu.addAction(tr("设置我的共享文件…"))
        settings_action.triggered.connect(lambda _checked=False: self.open_my_settings())
        return menu

    def _on_context_menu(self, pos) -> None:
        """表格右键：取消共享 / 设置我的共享文件。"""
        index = self.table.indexAt(pos)
        menu = self._menu_for_row(index.row() if index.isValid() else -1)
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def open_my_settings(self) -> None:
        dialog = ShareSettingsDialog(self.app, self)
        if dialog.exec() != QDialog.Accepted:
            return
        self.app.update_settings(**dialog.values())
        # 换了目录 ⇒ 根清单那一条的名字也换了，本机这一层必须退回根
        self._local_path = ""
        self.refresh_local()          # 换了目录/关了共享，表要跟着变
        self._recompute()
        entries = self.app.engine.share_entries()
        password = str(getattr(self.app.settings, "share_password", "") or "")
        if entries:
            names = "、".join(
                (str(e.get("name") or "") + ("/" if e.get("dir") else ""))
                for e in entries[:3]
            )
            more = tr(' 等 {0} 项').format(len(entries)) if len(entries) > 3 else ""
            self._show_status(
                tr('已共享 {0}{1}').format(names, more)
                + (tr("（设了密码，对方要输对才能看）") if password else tr("（无需密码）"))
                + " —— 别人（和你自己）看到的就是这几条，文件夹双击进去看明细"
            )
        else:
            self._show_status("还没挑要共享的文件或文件夹，或者它们已经被删了")

    # ------------------------------------------------------------------
    # 事件
    # ------------------------------------------------------------------

    def _on_share_list(self, ip: str, entries: list) -> None:
        self._asked.pop(ip, None)
        if not self._alive():
            return
        who = _peer_name(self.app, ip)
        self._recompute()
        rel = self._current_rel(ip)
        if rel:
            # 这一份是"进目录"的回包 —— 说清楚是哪个目录里的多少项
            folder = tr('{0} 的「{1}」').format(who, _show_rel(rel))
            self._show_status(
                tr('{0}里有 {1} 项').format(folder, len(entries)) if entries else tr('{0}是空目录').format(folder)
            )
            return
        if entries:
            self._show_status(tr('{0} 共享了 {1} 项').format(who, len(entries)), info=True)
        else:
            self._show_status(tr('{0} 那边没有共享文件（或者他关了共享）').format(who))

    def _on_share_error(self, ip: str, code: str) -> None:
        """对端要密码 / 密码不对 —— 原版就是这两种。"""
        self._asked.pop(ip, None)
        if not self._alive():
            return
        who = _peer_name(self.app, ip)
        if not share_proto.needs_password(code):
            self._show_status(f"{who}：{share_proto.error_message(code)}")
            if code.startswith(share_proto.ERR_PASSWORD_WRONG):
                # 这条是**对我们刚交的密码**的回答；同一批里剩下的"要密码"是
                # 尾巴，3 秒内一律不认 —— 否则刚写的"密码不正确"会被盖成
                # "需要密码"，用户根本看不到真正的原因。
                self._pwd_submitted[ip] = time.time()
            return
        # 刚交过密码：这条是**上一批**请求的尾巴，不算数（见 ``_pwd_submitted``）
        submitted = self._pwd_submitted.get(ip) or 0.0
        if submitted and time.time() - submitted < 3.0:
            return
        if ip in self._pwd_prompted:
            # 两条通道都为这一个人报"要密码"，只弹一次框（见 ``_pwd_prompted``）。
            # 这句顺手告诉用户**去哪儿补输**——框可能刚被他取消了。
            self._show_status(
                tr('{0} 的共享需要密码；点下面的「输入密码…」可以再输一次').format(who)
            )
            return
        self._pwd_prompted.add(ip)
        self._prompt_password(ip)

    # ---- 输入对方共享密码（§2.85 ⑫）----

    def _password_target(self) -> str:
        """「输入密码…」该输给谁：选中行那个人 → 上次进来的那个人 → 唯一的在线好友。"""
        picked = {ip for ip, _ in self._selected_keys() if ip}
        if len(picked) == 1:
            return picked.pop()
        if self._last_peer:
            return self._last_peer
        peers = [peer.ip for peer in self.app.engine.service.online_peers()]
        return peers[0] if len(peers) == 1 else ""

    def ask_password(self) -> bool:
        """按钮「输入密码…」：给某一位好友输共享密码，输完立刻重问他一遍。

        为什么要有这个按钮：对方**同时**共享了要密码和不要密码的资源时，
        公开那部分会正常列出来，表里看起来"已经有内容了"，可要密码那部分
        一直不出现；如果那次自动弹的框被取消了（或者当时不在电脑前），
        用户就再也没有地方输入密码 —— 用户实测报的就是这个（§2.85 ⑫）。
        """
        ip = self._password_target()
        if not ip:
            self._show_status(
                "先在表里选中一位好友的共享条目，或者从聊天窗的「共享文件」按钮进来"
            )
            return False
        # ★ 弹框之前就要记账：``PasswordDialog`` 是**模态**的，它自己的嵌套事件
        #   循环会继续投递信号 —— 这期间到达的"要密码"如果不认，就会在用户还没
        #   输完时**再弹一个框**（1.6.8 的 bug，用户看到的是"输一次弹两次"）。
        self._pwd_prompted.add(ip)
        return self._prompt_password(ip)

    def ask_password_text(self, who: str) -> tuple[str, bool]:
        """弹密码框，返回 ``(密码, 是否点了确定)``。

        **单独提一个方法**，只为一件事：测试要一个能替身的口子。真弹
        ``exec()`` 在无人值守的测试里会直接把进程挂住。
        """
        dlg = PasswordDialog(self, who)
        try:
            ok = dlg.exec() == QDialog.DialogCode.Accepted
            return (dlg.text() if ok else ""), ok
        finally:
            dlg.deleteLater()

    def _prompt_password(self, ip: str) -> bool:
        """弹密码框并提交；返回"用户确实交了密码"。"""
        who = _peer_name(self.app, ip)
        # 不显示"密码提示问题"：那是**我自己的**提示语（share_password_tip），
        # 对端从没把它发过来，摆在这儿等于告诉用户一句假的提示。
        password, ok = self.ask_password_text(who)
        if not ok:
            self._show_status(tr('{0} 的共享需要密码，已取消').format(who))
            return False
        # ★ 1.7.3：**不再对内容做任何判断**，用户输什么就发什么。
        #   1.7.2 在这里加了 `if not password.strip(): 不发`，那是错的 ——
        #   用户当场说明「密码就是两个空格」（README §2.86 ⑰）。密码是**逐字节**
        #   比的，"看起来是空白"不代表"不是密码"，替用户 strip / 拒发只会让人
        #   永远进不去。能做的只有如实显示（框里那行"已输入 N 个字符"）。
        if not self.app.engine.submit_share_password(ip, password):
            self._show_status(tr('{0} 不在线').format(who))
            return False
        logging.getLogger("linx.ui").info(
            "共享密码已提交：%d 个字符，对端 %s", len(password), ip
        )
        self._pwd_submitted[ip] = time.time()
        self._show_status(
            tr('已提交密码（{0} 个字符），正在等 {1} 回列表…').format(len(password), who)
        )
        return True

    def select_peer(self, ip: str) -> None:
        """从联系人右键/聊天窗进来时，把这个人的行选中并把滚动条带过去。"""
        # 用户主动点了一次 → 允许再弹一次密码框（上次可能是他点了取消）
        self._pwd_prompted.discard(ip)
        self._pwd_submitted.pop(ip, None)
        self._last_peer = ip
        self._recompute()
        rows = [
            row
            for row in range(self.table.rowCount())
            if str(self.table.item(row, 0).data(Qt.UserRole + 1)) == ip
        ]
        if not rows:
            # 还没他的清单：直接问一次（用户点了那颗按钮就是要看他的）。
            # 问的是**根清单**，所以他之前停在哪一层得先忘掉，否则位置栏会
            # 还写着"soft"，而表里装的其实是根 —— 两处对不上。
            self._levels.pop(ip, None)
            if self._focus is not None:
                # ★ 1.8.42：既然要改问他的**根清单**，就别还停在别人
                # 的目录层里，否则回包到了也没地方显示（§2.131）。
                self._focus = None
                self._recompute()
            if self._ask_root(ip):
                self._show_status(tr('正在问 {0} 要共享列表…').format(_peer_name(self.app, ip)), info=True)
            return
        self.table.clearSelection()
        for row in rows:
            self.table.selectRow(row)
        self.table.scrollToItem(self.table.item(rows[0], 0))
        self._update_buttons()
