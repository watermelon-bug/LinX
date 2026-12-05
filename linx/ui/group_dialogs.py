"""群相关的四个对话框 —— **照原版逐像素/逐字重做**（§2.85）。

本模块里的每个尺寸、每句文案、每个控件位置都来自 2026-10-31 对本机原版
飞秋 3.0.0.1 的实机取证（``tools/dump_hwnd_children.py`` 读运行时控件树 +
``tools/shot_hwnd.py`` 用 ``PrintWindow`` 抓像素），不是照官方说明猜的：

====================  =========  ====================================
窗口                  客户区      控件数
====================  =========  ====================================
新建群                 774x550    29
修改群资料             514x373    28
管理群成员             607x520    10
请输入群主密码或管理员密码  285x167   8
====================  =========  ====================================

坐标用**绝对定位**而不是布局：这四个对话框在原版里都是固定尺寸、不能拉大，
用布局反而会因为 Qt 的字号/边距算出跟原版差几个像素的位置。绝对定位能
一对一抄过来，也让日后拿截图比对时好对（每个控件就是取证表里那一行）。

::

    新建群：
    ┌ 群资料设置 ─────────────┐ ┌ 群成员设置(…) ───────────────────┐
    │ 群号码: [1143121437 ]   │ │ ☑ PC      DESKTOP-… PC  自己  …  │
    │ 群名称: [            ]  │ │ ☐ haka    DESKTOP-… haka 我的好友│
    │ 群主密码: [          ]  │ │                                  │
    │ 密码确定: [          ]  │ │                                  │
    │ (注:群主的权限大于…)     │ │                                  │
    │ 管理员密码: [        ]  │ │                                  │
    │ 密码确定: [          ]  │ │        [刷新][全选][全不选][反向] │
    │ 群简介: [            ]  │ └──────────────────────────────────┘
    │ 群公告: [            ]  │      [确定]            [取消]
    │ ☑允许其他用户搜索群…    │
    └────────────────────────┘
"""

from __future__ import annotations

import logging
import os
import re
import socket
import sys
import time
from typing import Optional

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QFont, QFontMetrics
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QDialog,
    QFileDialog,
    QGroupBox,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from ..model import groups as groups_mod
from ..model import share as share_mod
from ..i18n import tr, TrTable

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------
# 原版文案（**连标点一起抄**；原版本身半角全角混用，别"顺手统一"）
# --------------------------------------------------------------------------

#: 新建群左下角勾选框。字符串表 5701。
TEXT_SEARCHABLE = tr("允许其他用户搜索群时搜索到此群")

#: 勾选框下面那段说明。注意前两个逗号是**半角**、后面的逗号是**全角** ——
#: 原版资源里就这么混着（手打的中文），照抄。
TEXT_SEARCHABLE_HINT_NEW = (
    tr("(如果允许,群名称、群号、群主、群简介成员数将对搜索用户可见，"
    "群公告不可见，对方如果搜索到此群后，可以发出加入群邀请，"
    "您同意就可以让此用户加入群中)")
)

#: 「修改群资料」里同一段说明只有前半句，且以「群公告不可见)」收尾。
TEXT_SEARCHABLE_HINT_EDIT = (
    tr("(如果允许,群名称、群号、群主、群简介成员数将对搜索用户可见，群公告不可见)")
)

TEXT_OWNER_HINT_NEW = (
    tr("(注:群主的权限大于管理员的权限,群主用群主密码可以重新设置或修改管理员密码)")
)
#: 「修改群资料」里少了「或修改」三个字 —— 原版两个对话框的文案**不一样**。
TEXT_OWNER_HINT_EDIT = (
    tr("(注:群主的权限大于管理员的权限,群主用群主密码可以重新设置管理员密码)")
)
TEXT_ADMIN_HINT = tr("(注:管理员可以修改群资料(不能修改群主密码),增加或删除群成员)")

#: 成员表标题。原版写的是「正使用飞鸽」（飞鸽 = IPMSG），不是「未使用」。
TEXT_MEMBER_GROUP_NEW = (
    tr("群成员设置(正使用飞鸽或不允许加入群的不可见),点击列标题可排序")
)
TEXT_MEMBER_NOTE_MANAGE = (
    tr("注:(正使用飞鸽或已设置不允许加入群的用户不可见),点击列标题可排序")
)

#: 成员表的列（原版 6 列，另有一列**勾选框**不是列，是 ListView 的
#: ``LVS_EX_CHECKBOXES``；所以表头看到的第一个小方块其实是勾选列的表头）。
MEMBER_COLUMNS = TrTable([tr("用户名"), tr("主机"), tr("登录名"), tr("组名"), tr("自定义组名"), tr("IP地址")])
MEMBER_WIDTHS = [72, 96, 60, 56, 88, 95]

#: 群对话框里的小输入框专用样式（§2.87）。
#:
#: 原版「新建群 / 修改群资料 / 身份密码」这几个窗里的输入框都是 **20px 高**，
#: 而全局 QSS 给 ``QLineEdit`` 设的是 ``padding: 5px 8px`` —— 20 − 2(边框) − 10
#: 只剩 **8px** 给文字，而微软雅黑 9pt 的行高是 **15px** ⇒ 群号码的数字、群名称
#: 的字**上下被削掉一半**（用户看到的"内容显示不全"）。
#: 这里只覆盖内边距，边框/底色等其余属性仍按全局 QSS 合并。
SMALL_EDIT_QSS = "QLineEdit, QPlainTextEdit { padding: 0px 4px; }"

#: 空群名时原版的提示（字符串表 17400，**带句号**）。
TEXT_NEED_NAME = tr("您还没有输入群名称。")


def _label(parent: QWidget, text: str, x: int, y: int, w: int, h: int = 15) -> QLabel:
    lab = QLabel(text, parent)
    lab.setGeometry(x, y, w, h)
    return lab


def _hint(parent: QWidget, text: str, x: int, y: int, w: int, h: int) -> QLabel:
    """说明性小字：会自动折行，原版就是几条 ``Static`` 一口气写满然后折。"""
    lab = QLabel(text, parent)
    lab.setGeometry(x, y, w, h)
    lab.setWordWrap(True)
    lab.setObjectName("groupHint")
    return lab


def _line(parent: QWidget, x: int, y: int, w: int = 164, h: int = 20) -> QLineEdit:
    edit = QLineEdit(parent)
    edit.setGeometry(x, y, w, h)
    return edit


def _pwd(parent: QWidget, x: int, y: int, w: int = 164, h: int = 20) -> QLineEdit:
    edit = _line(parent, x, y, w, h)
    edit.setEchoMode(QLineEdit.Password)
    return edit


def _multi(parent: QWidget, x: int, y: int, w: int, h: int) -> QPlainTextEdit:
    """群简介 / 群公告：原版是带**纵向滚动条**的多行编辑框（实测 scrollbar 常显）。"""
    edit = QPlainTextEdit(parent)
    edit.setGeometry(x, y, w, h)
    edit.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
    edit.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    edit.setLineWrapMode(QPlainTextEdit.WidgetWidth)
    return edit


def _button(parent: QWidget, text: str, x: int, y: int, w: int = 75, h: int = 21):
    btn = QPushButton(text, parent)
    btn.setGeometry(x, y, w, h)
    return btn


def _fit_buttons(buttons, left: int, y: int, gap: int = 20,
                 bottom: Optional[int] = None) -> None:
    """按**文字实际宽度**给一排按钮定宽（§2.86）。

    原版这批按钮是 ``62x20`` 紧排的，那是**宋体 9pt** 下的宽度；我们基准字体是
    微软雅黑，``反向选择`` 四个字就要 ~62px，加上 QSS 的 ``padding: 5px 8px``
    左右各 8px ⇒ 62px 的框只放得下两个字，「反向选择」被截成「向选」。
    这里改成：宽度取 ``max(原版宽, sizeHint)``，等间距重排，
    整排的左右跨度仍然贴着原版那一块（59 ~ 394）。
    """
    x = left
    for btn in buttons:
        w = max(62, btn.sizeHint().width())
        h = btn.sizeHint().height()
        if bottom is not None:
            y2 = min(y, bottom - h)
            h = min(h, bottom - y2)
        else:
            y2 = y
        btn.setGeometry(x, y2, w, h)
        x += w + gap


def _use_pixel_font(dialog: QDialog) -> None:
    """非 Windows 上把本对话框统一降到 9pt，匹配写死的像素布局。

    Linux 缺省字号是 10pt（`_default_font_size()`），而这一批对话框的控件
    坐标/列宽是照原版宋体 9pt 逐像素量的。10pt 的汉字宽 13px（9pt 是 12px），
    于是「设置我的群共享文件」「向选择的/用户发送/加群邀请」等按钮文字被
    挤出框外，表格也出现多余省略号。只在这几个对话框内部降字号，主界面仍用
    平台默认字号，不影响可读性。
    """
    if sys.platform == "win32":
        return
    font = QFont(dialog.font())
    if font.pointSize() > 9:
        font.setPointSize(9)
        dialog.setFont(font)
    # 应用级 QSS 的 `* { font-size: 10pt }` 会压过继承字体，控件级样式更优先。
    dialog.setStyleSheet("* { font-size: 9pt; }")


class MemberTable(QTableWidget):
    """群成员表：第一列勾选框 + 原版那 6 列。

    原版的勾选列是 ``LVS_EX_CHECKBOXES``（不是列），表头因此只有 6 项；
    Qt 里没有等价物，只能拿第 0 列放 ``CheckState`` 并在表头留空 ——
    这样表头文字仍是 6 个，跟原版一致。
    """

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(0, len(MEMBER_COLUMNS) + 1, parent)
        self.setHorizontalHeaderLabels([""] + list(MEMBER_COLUMNS))
        self.verticalHeader().setVisible(False)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setShowGrid(True)
        self.setAlternatingRowColors(False)
        # 不许折行：`PC-PEER` 在窄列里会被拆成两行，看着像两条记录（§2.86）
        self.setWordWrap(False)
        self.setTextElideMode(Qt.ElideRight)
        self.setColumnWidth(0, 18)
        for i, w in enumerate(MEMBER_WIDTHS):
            self.setColumnWidth(i + 1, w)
        head = self.horizontalHeader()
        head.setSectionResizeMode(0, QHeaderView.Fixed)
        head.setStretchLastSection(True)
        head.setHighlightSections(False)
        # Qt 默认最小列宽 ~31，勾选列没必要这么宽（省下来的给 IP 列）
        head.setMinimumSectionSize(16)

    def fill(self, rows: list[dict], checked: Optional[set[str]] = None) -> None:
        """``rows`` 是 ``[{name, host, login, group, custom, ip}]``。"""
        checked = checked or set()
        self.setRowCount(0)
        for row in rows:
            r = self.rowCount()
            self.insertRow(r)
            box = QTableWidgetItem()
            box.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable | Qt.ItemIsSelectable)
            box.setCheckState(
                Qt.Checked if row.get("ip") in checked else Qt.Unchecked
            )
            self.setItem(r, 0, box)
            for i, key in enumerate(("name", "host", "login", "group", "custom", "ip")):
                self.setItem(r, i + 1, QTableWidgetItem(str(row.get(key) or "")))
        self.fit_columns()

    def fit_columns(self) -> None:
        """按**实际字体**重算列宽，保证没有一列被切（§2.86）。

        原版那套 ``72/96/60/56/88/95``（``MEMBER_WIDTHS``）是**宋体 9pt** 下量的：
        我们用微软雅黑，同字号每个汉字更宽，照抄的总和 485px 还超出可视区
        465px ⇒ 横向滚动条冒出来、``172.31.58.26`` 被截成 ``172.31.58.2``、
        ``PC-PEER`` 折成两行。这里改成：先量"表头与内容里最宽的那一行"，
        再整体等比缩到刚好放得下（缩的时候不破表头文字的底线）。
        """
        fm = self.fontMetrics()
        want: list[int] = []
        floor: list[int] = []
        for i in range(self.columnCount()):
            head = self.horizontalHeaderItem(i)
            head_text = head.text() if head else ""
            floor.append(fm.horizontalAdvance(head_text) + 12)
            need = max(floor[-1], 18 if i == 0 else 40)
            for r in range(self.rowCount()):
                item = self.item(r, i)
                if item is not None:
                    # 10px：微软雅黑 9pt 下 `PC-PEER` 本身就要 115px，
                    # 留白再大就装不下整行 7 列了（§2.86）
                    need = max(need, fm.horizontalAdvance(item.text()) + 10)
            want.append(need)

        # 可视宽度 = 控件宽度 − 边框 − 竖向滚动条
        # 滚动条**确实会出现**才扣它那 14px：行数装得下时白扣 14px，
        # 直接把「用户名」列挤掉 2px（deepos-haha 变成 deepos-ha…，§2.86）
        rows_h = self.verticalHeader().length()
        bar = (self.verticalScrollBar().sizeHint().width()
               if rows_h > self.viewport().height() else 0)
        budget = max(120, self.width() - 8 - bar)
        want[0] = 18
        if sum(want) > budget:
            # 「主机」「IP地址」是这张表的信息主体，先给它们留满（列序号 2 / 6），
            # 剩下的宽度按比例分给用户名/登录名/组名/自定义组名 —— 名字太长就省略号
            keep = {2, 6}
            fixed = sum(want[i] for i in keep) + want[0]
            rest = [i for i in range(1, len(want)) if i not in keep]
            left = max(0, budget - fixed)
            needs = sum(want[i] for i in rest) or 1
            scale = left / needs
            for i in rest:
                want[i] = max(30, int(want[i] * scale))
            # 取舍整误差：超了就削"最富余"的那列，直到放得下
            guard = 400
            while sum(want) > budget and guard > 0:
                guard -= 1
                idx = max(range(len(want)), key=lambda i: want[i] - floor[i]
                          if i != 0 and i not in keep else -1)
                if want[idx] <= 20:
                    break
                want[idx] -= 1
        if sum(want) > budget:
            # 兜底：连主机/IP 都保不住（字体异常宽、窗口被压得很小）。
            # 宁可让单元格出省略号，也不许冒横向滚动条 —— 滚动条会让人以为
            # 右边还有内容，而实际上一列都看不见了。
            scale = budget / sum(want)
            for i in range(1, len(want)):
                want[i] = max(18, int(want[i] * scale))
            guard = 400
            while sum(want) > budget and guard > 0:
                guard -= 1
                idx = max(range(1, len(want)), key=lambda i: want[i])
                if want[idx] <= 18:
                    break
                want[idx] -= 1
        for i, w in enumerate(want):
            self.setColumnWidth(i, w)

    def showEvent(self, event) -> None:            # noqa: N802 - Qt 命名
        # 首次 show 之后 viewport 才有真实宽度（滚动条也在这一刻才让出来）
        super().showEvent(event)
        self.fit_columns()

    def checked_ips(self) -> list[str]:
        out = []
        for r in range(self.rowCount()):
            item = self.item(r, 0)
            ip = self.item(r, 6)
            if item and ip and item.checkState() == Qt.Checked:
                out.append(ip.text())
        return out

    def all_ips(self) -> list[str]:
        out = []
        for r in range(self.rowCount()):
            ip = self.item(r, 6)
            if ip:
                out.append(ip.text())
        return out

    def set_all(self, on: bool) -> None:
        for r in range(self.rowCount()):
            item = self.item(r, 0)
            if item:
                item.setCheckState(Qt.Checked if on else Qt.Unchecked)

    def invert(self) -> None:
        for r in range(self.rowCount()):
            item = self.item(r, 0)
            if item:
                item.setCheckState(
                    Qt.Unchecked if item.checkState() == Qt.Checked else Qt.Checked
                )


def _self_row(app) -> dict:
    """原版「新建群」成员表的第一行：**自己**（§2.85 取证，默认 ☑）。

    字段跟 ``MainWindow.self_peer()`` 用同一套身份 —— 主窗好友树「自己」
    节点下面那一行就是这个人，别在两处算出两个名字 / 两个 IP。
    原版那行「组名」是空的、「自定义组名」才是「自己」，别填反。
    """
    engine = getattr(app, "engine", None)
    settings = getattr(app, "settings", None)
    # §2.113：**用户名列**显示的是报文的 SenderName，也就是"用户名→登录名"；
    # **登录名列**才是系统账号。以前两列同源（都是 settings.user_name），
    # 没设昵称的人这两列会一起空掉。
    raw = (getattr(settings, "user_name", "") or "").strip()
    name = (getattr(settings, "display_name", "") or "").strip() or raw
    login = (getattr(settings, "login_name", "") or "").strip() or name
    host = (getattr(engine, "host_name", "") or "").strip()
    if not host:
        try:
            host = socket.gethostname().split(".")[0].upper()
        except Exception:                          # noqa: BLE001
            host = ""
    # ★ 1.9.62（§2.216）：**不许再"取第一个非回环网卡"** —— 枚举顺序里
    #   APIPA（169.254.x）常常排在前面，界面就显示成 169.254.x，而原版显示的是
    #   172.17.x。统一走 `engine.self_ip()`（真实内网段优先、APIPA 垫底）。
    ip = ""
    try:
        ip = engine.self_ip()
    except Exception:                              # noqa: BLE001 - fake app / 引擎没起
        ip = ""
    if not ip:
        ip = "127.0.0.1"
    return {
        "name": name,
        "host": host,
        "login": login,
        "group": "",
        "custom": "自己",
        "ip": ip,
        "_self": True,
    }


def member_rows(app, ips: Optional[list[str]] = None, *,
                include_self: bool = False) -> list[dict]:
    """把对端 IP 变成成员表的六列。

    列的来源：用户名 / 主机 / 登录名 / 组名 都来自 ``Peer``，
    「自定义组名」是本机给这个好友分的组（原版那一列显示「自己」「我的好友」），
    「IP地址」原样。

    **只列当前在线的对端** —— 原版两个对话框的分组框/注释里写得很明白：

    * 新建群：``群成员设置(正使用飞鸽或不允许加入群的不可见)``
    * 管理群成员：``注:(正使用飞鸽或已设置不允许加入群的用户不可见)``

    1.7.9 曾在这里把 ``history.load_peers()``（历史联系人，含离线）并进来，
    结果是"离线的人全被列出来，还带着过期的主机名"（用户 1.7.10 反馈）。
    这里不再合并：``ips`` 给定时只认给定的那些 IP（管理群成员用它列既有成员，
    名字仍然从 ``engine.get_peer()`` 回落到历史联系人去取）。

    ★ 1.8.5：``include_self=True`` 时最前面补一行「自己」（原版默认 ☑、
    「自定义组名」=「自己」）；在线好友那行「自定义组名」是「我的好友」、
    「登录名」原版就是用户名，Peer 没带时回落到 ``name``。
    只有「新建群」用 ``include_self`` ——「管理群成员」列的是**可邀请的
    在线用户**，别把自己塞进去（否则「向选择的用户发送加群邀请」会发给自己）。
    """
    engine = getattr(app, "engine", None)
    pool: list[str] = []
    if ips is not None:
        pool = [ip for ip in ips if ip]
    else:
        try:
            pool = [p.ip for p in engine.online_peers()]
        except Exception:                       # noqa: BLE001 - 引擎没起也不该炸
            pool = []
        if getattr(engine, "self_ip", ""):
            pool = [ip for ip in pool if ip != engine.self_ip]
    out: list[dict] = []
    if ips is None and include_self:
        out.append(_self_row(app))
    for ip in pool:
        peer = None
        try:
            peer = engine.get_peer(ip)
        except Exception:                       # noqa: BLE001
            peer = None
        out.append(
            {
                "name": getattr(peer, "name", "") or "",
                "host": getattr(peer, "host", "") or "",
                "login": (getattr(peer, "login_name", "") or ""
                          or getattr(peer, "name", "") or ""),
                "group": getattr(peer, "group", "") or "",
                "custom": "我的好友",
                "ip": ip,
            }
        )
    return out


def group_member_entries(app, group: dict) -> list[dict]:
    """群成员行（含 IP）—— 主窗「群」视图与群聊窗右栏共用。

    ★ 原版成员行右边没显示全的**是 IP**，拖动底部横向滚动条才看得到
    （用户 1.8.5 两次指出：主窗「群」视图、群聊窗红框里的成员列表都是）。
    所以 ``text`` 把 IP 放在最后，控件自己别加省略号。

    ★ 原版的成员数是**含自己**的（``成员列表(2/2)`` = 自己 + 对方），
    本版 ``group["members"]`` 只存对端 IP，所以这里补一行自己。
    自己那行的 ``ip`` 给空串 —— 双击自己不开单聊窗。

    :return: ``[{"text": 文字, "online": 是否在线, "ip": 对端IP}, ...]``，
             第一项永远是自己。
    """
    from ..net.transport import primary_mac

    engine = getattr(app, "engine", None)
    settings = getattr(app, "settings", None)
    self_name = (
        (getattr(settings, "display_name", "") or "").strip()
        or (getattr(settings, "user_name", "") or "").strip()
        or "我"
    )
    self_host = (getattr(engine, "host_name", "") or "").strip()
    if not self_host:
        try:
            self_host = socket.gethostname().split(".")[0].upper()
        except Exception:                          # noqa: BLE001
            self_host = ""
    # ★ 1.9.62（§2.216）：与其它窗口用同一个来源（见上）
    self_ip = ""
    try:
        self_ip = engine.self_ip()
    except Exception:                              # noqa: BLE001 - 引擎没起 / fake app
        self_ip = ""
    if not self_ip:
        self_ip = "127.0.0.1"
    try:
        self_mac = primary_mac()
    except Exception:                              # noqa: BLE001
        self_mac = ""
    tag = f"{self_name}({self_mac})" if self_mac else self_name
    self_text = (f"{tag} ({self_host}) {self_ip}" if self_host
                 else f"{tag} {self_ip}")
    out: list[dict] = [{"text": self_text, "online": True, "ip": ""}]

    # ★ 1.9.23（§2.164）：**同一台机器多网卡**。原版群消息走组播，双网卡
    #   机器会从每个接口各发一份，我们按**源 IP** 记成员 ⇒ 同一台机被记成两个
    #   成员（用户截图：两行都是 ``PC-PEER``，只有 IP 不同）。
    #   显示层按 **MAC（优先）→ 主机名+昵称（次选）** 合并成一行；成员表本身
    #   不动 —— 单播分块仍要覆盖每个网卡，删 IP 可能让某个网段失联。
    grouped: dict[str, dict] = {}
    order: list[str] = []
    for raw in (group.get("members") or []):
        ip = str(raw or "").strip()
        if not ip:
            continue
        peer = None
        try:
            peer = engine.get_peer(ip)
        except Exception:                          # noqa: BLE001
            peer = None
        name = (getattr(peer, "display_name", "") or getattr(peer, "name", "")
                or ip)
        host = getattr(peer, "host", "") or ""
        try:
            mac = engine.group_mac(ip)
        except Exception:                          # noqa: BLE001
            mac = ""
        try:
            online = bool(app.is_online(ip))
        except Exception:                          # noqa: BLE001
            online = False
        # 合并键：MAC 最可靠（同机多网卡 MAC 相同）；没有 MAC 时退到
        # 「主机名 + 昵称」。两者都空就各算各的 —— 宁可多一行，也不把
        # 两个陌生机器并成一个人。
        key = (mac or "").strip().upper()
        if not key and host.strip():
            key = f"{host.strip().upper()}\x1f{name.strip()}"
        if not key:
            key = ip
        seen = _peer_seen(peer)
        slot = grouped.get(key)
        if slot is None:
            grouped[key] = {
                "ip": ip, "ips": [ip], "name": name, "host": host,
                "mac": mac, "online": online, "seen": seen,
            }
            order.append(key)
        else:
            slot["ips"].append(ip)
            slot["online"] = slot["online"] or online
            if seen > slot["seen"]:
                # 主 IP 用最近活跃的那个：双击开单聊时它最可能通
                slot.update(ip=ip, name=name, host=host, mac=mac, seen=seen)

    for key in order:
        entry = grouped[key]
        label = (
            f"{entry['name']}({entry['mac']})" if entry["mac"] else str(entry["name"])
        )
        text = (
            f"{label} ({entry['host']}) {entry['ip']}"
            if entry["host"] else f"{label} {entry['ip']}"
        )
        out.append({
            "text": text,
            "online": entry["online"],
            "ip": entry["ip"],
            # 同一台机器的其它网卡地址：给悬停提示用，界面上只显示主 IP
            "ips": list(entry["ips"]),
        })
    return out


def _peer_seen(peer) -> float:
    """对端最后一次活跃时间；取不到就当 0（只用于挑主 IP）。"""
    try:
        return float(getattr(peer, "last_seen", 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def group_member_labels(app, group: dict) -> list[tuple[str, bool]]:
    """兼容入口：只要 ``(文字, 是否在线)`` 两列。"""
    return [(e["text"], e["online"]) for e in group_member_entries(app, group)]


def add_member_row(widget: QListWidget, text: str, ip: str = "",
                   index: Optional[int] = None) -> QListWidgetItem:
    """往成员列表加一行：行尾 IP 不许被省略号吃掉，且必须能横向拖到。

    ``setTextElideMode(Qt.ElideNone)`` 只保证不画 "…"；QListWidget 还得按
    文字**实际字宽**给 item 一个 ``sizeHint``，横向滚动条才稳定出现 —— 原版
    那颗底部滚动条就是用来看行尾 IP 的（用户 1.8.5 指出）。

    IP 单独存在 ``UserRole+1``：双击成员行时拿它开单聊窗（``UserRole``
    留给群 id，主窗群视图要用）。
    """
    item = QListWidgetItem(text)
    fm = QFontMetrics(widget.font())
    item.setSizeHint(QSize(fm.horizontalAdvance(text) + 12,
                           max(20, fm.height() + 4)))
    item.setData(Qt.UserRole + 1, ip)
    item.setToolTip(text)
    if index is None:
        widget.addItem(item)
    else:
        # 展开某个群时要把成员行插到**群行后面**，不能 append 到列表末尾。
        widget.insertItem(index, item)
    return item


class IdentityDialog(QDialog):
    """「请输入群主密码或管理员密码」—— 285x167，8 个控件。

    取证要点（§2.85）：

    * 标题写「群主密码**或**管理员密码」，但里面是**三个**单选钮：
      群主 / 管理员 / 成员，默认停在**成员**上（不是群主）；
    * 选哪个身份就只比对**那个身份自己的**密码；
    * 没设密码的群，空密码直接放行 —— 实测空密码选「群主」点确定，
      原版当场打开「修改群资料」。
    """

    def __init__(self, group: dict, parent: Optional[QWidget] = None):
        super().__init__(parent)
        _use_pixel_font(self)
        self.group = group
        self.setWindowTitle(tr("请输入群主密码或管理员密码"))
        self.setFixedSize(285, 167)
        self.setModal(True)
        self.setStyleSheet(SMALL_EDIT_QSS)      # 20px 高的框装不下全局的 5px 内边距

        box1 = QGroupBox(tr("请选择您的身份"), self)
        box1.setGeometry(13, 6, 260, 47)
        self.radios = {}
        self._grp = QButtonGroup(self)
        for ident, text, x, w in (
            (groups_mod.IDENTITY_OWNER, "群主", 22, 48),
            (groups_mod.IDENTITY_ADMIN, "管理员", 97, 60),
            (groups_mod.IDENTITY_MEMBER, "成员", 180, 60),
        ):
            rb = QRadioButton(text, box1)
            rb.setGeometry(x, 20, w, 20)
            self._grp.addButton(rb)
            self.radios[ident] = rb
        # 默认停在「成员」—— 原版实测就是这样，虽然窗口标题在问群主/管理员密码
        self.radios[groups_mod.IDENTITY_MEMBER].setChecked(True)

        box2 = QGroupBox(tr("请输入密码:"), self)
        box2.setGeometry(14, 61, 257, 51)
        _label(box2, tr("密码:"), 14, 24, 41)
        self.pwd_edit = _pwd(box2, 65, 20, 177, 20)

        self.ok_btn = _button(self, tr("确定"), 46, 132)
        self.ok_btn.setDefault(True)
        self.ok_btn.clicked.connect(self._on_ok)
        self.cancel_btn = _button(self, tr("取消"), 151, 132)
        self.cancel_btn.clicked.connect(self.reject)

    def identity(self) -> str:
        for ident, rb in self.radios.items():
            if rb.isChecked():
                return ident
        return groups_mod.IDENTITY_MEMBER

    def _on_ok(self) -> None:
        if not groups_mod.identity_ok(self.group, self.identity(), self.pwd_edit.text()):
            QMessageBox.warning(self, self.windowTitle(), tr("您输入的密码不正确。"))
            self.pwd_edit.setFocus()
            self.pwd_edit.selectAll()
            return
        self.accept()


class NewGroupDialog(QDialog):
    """「新建群」—— 774x550 客户区，29 个控件，**一个都没少**。

    和 1.7.8 那版的区别（那版只有三个字段，被用户判为"对标了个寂寞"）：

    ================  ==========================================
    字段              说明
    ================  ==========================================
    群号码            只读，打开时随机生成 10 位十进制
    群名称            必填，空着点确定用原版文案 ``您还没有输入群名称。``
    群主密码 + 密码确定   设了之后改群资料要验证
    管理员密码 + 密码确定  同上，权限小于群主
    群简介            多行（4 行高，纵向滚动条常显）
    群公告            多行（比简介高一点）
    允许…搜索到此群    勾选框 + 三段说明文字
    成员表            勾选列 + 6 列，下面 刷新/全选/全不选/反向选择
    ================  ==========================================
    """

    def __init__(self, app, parent: Optional[QWidget] = None):
        super().__init__(parent)
        _use_pixel_font(self)
        self.app = app
        self.setWindowTitle(tr("新建群"))
        self.setFixedSize(774, 550)
        self.setModal(True)
        self.setStyleSheet(SMALL_EDIT_QSS)      # 20px 高的框装不下全局的 5px 内边距

        # ---------------- 左：群资料设置 ----------------
        left = QGroupBox(tr("群资料设置"), self)
        left.setGeometry(6, 4, 258, 504)

        _label(left, tr("群号码:"), 12, 21, 50)
        self.no_edit = _line(left, 84, 18, 164)
        self.no_edit.setReadOnly(True)          # 原版 ES_READONLY + 浅蓝底
        self.no_edit.setText(groups_mod.new_group_no())
        self.no_edit.setObjectName("groupNoEdit")

        _label(left, tr("群名称:"), 12, 50, 50)
        self.name_edit = _line(left, 84, 47, 164)

        _label(left, tr("群主密码:"), 12, 74, 66)
        self.pwd_owner_edit = _pwd(left, 84, 71, 164)
        _label(left, tr("密码确定:"), 12, 102, 66)
        self.pwd_owner2_edit = _pwd(left, 84, 99, 164)
        _hint(left, TEXT_OWNER_HINT_NEW, 81, 123, 170, 59)

        _label(left, tr("管理员密码:"), 12, 192, 66)
        self.pwd_admin_edit = _pwd(left, 84, 189, 164)
        _label(left, tr("密码确定:"), 12, 221, 66)
        self.pwd_admin2_edit = _pwd(left, 84, 218, 164)
        _hint(left, TEXT_ADMIN_HINT, 83, 245, 162, 48)

        _label(left, tr("群简介:"), 12, 300, 50)
        self.intro_edit = _multi(left, 84, 302, 164, 42)

        _label(left, tr("群公告:"), 11, 350, 50)
        self.notice_edit = _multi(left, 83, 351, 164, 54)

        self.searchable_check = QCheckBox(TEXT_SEARCHABLE, left)
        self.searchable_check.setGeometry(14, 410, 227, 20)
        _hint(left, TEXT_SEARCHABLE_HINT_NEW, 15, 431, 234, 66)

        # ---------------- 右：群成员设置 ----------------
        right = QGroupBox(TEXT_MEMBER_GROUP_NEW, self)
        right.setGeometry(273, 3, 495, 506)

        self.table = MemberTable(right)
        self.table.setGeometry(6, 19, 483, 443)

        self.refresh_btn = _button(right, tr("刷新"), 59, 475, 62, 20)
        self.refresh_btn.clicked.connect(self._reload_members)
        self.all_btn = _button(right, tr("全选"), 149, 475, 62, 20)
        self.all_btn.clicked.connect(lambda: self.table.set_all(True))
        self.none_btn = _button(right, tr("全不选"), 240, 475, 62, 20)
        self.none_btn.clicked.connect(lambda: self.table.set_all(False))
        self.inv_btn = _button(right, tr("反向选择"), 332, 475, 62, 20)
        self.inv_btn.clicked.connect(self.table.invert)
        # 原版四颗是 62x20 紧排；我们的字体装不下「反向选择」，重排一次（§2.86）
        _fit_buttons(
            [self.refresh_btn, self.all_btn, self.none_btn, self.inv_btn],
            59, 471, gap=20, bottom=502,
        )

        # ---------------- 底：确定 / 取消 ----------------
        # 原版这两个按钮**不在正中间**：确定压着左栏的右半、取消压着右栏左半
        self.ok_btn = _button(self, tr("确定"), 221, 514)
        self.ok_btn.setDefault(True)
        self.ok_btn.clicked.connect(self._on_ok)
        self.cancel_btn = _button(self, tr("取消"), 405, 514)
        self.cancel_btn.clicked.connect(self.reject)

        self._self_ips: set[str] = set()
        self._reload_members()
        self.name_edit.setFocus()

    # ------------------------------------------------------------------

    def _reload_members(self) -> None:
        # 原版一进来就有两行：☑「自己」+ 未勾选的在线好友（§2.85 取证表）。
        # 1.8.5 之前只列在线好友、还把 self_ip 过滤掉，用户看到的就是
        # 「这里没有其他人，原版有」。
        rows = member_rows(self.app, include_self=True)
        self._self_ips = {r["ip"] for r in rows if r.get("_self")}
        self.table.fill(rows, self._self_ips)

    def _on_ok(self) -> None:
        if not self.name_edit.text().strip():
            QMessageBox.warning(self, self.windowTitle(), TEXT_NEED_NAME)
            self.name_edit.setFocus()
            return
        if self.pwd_owner_edit.text() != self.pwd_owner2_edit.text():
            QMessageBox.warning(self, self.windowTitle(), tr("群主密码两次输入不一致。"))
            self.pwd_owner2_edit.setFocus()
            return
        if self.pwd_admin_edit.text() != self.pwd_admin2_edit.text():
            QMessageBox.warning(self, self.windowTitle(), tr("管理员密码两次输入不一致。"))
            self.pwd_admin2_edit.setFocus()
            return
        self.accept()

    def values(self) -> dict:
        return {
            "no": self.no_edit.text().strip(),
            "name": self.name_edit.text().strip(),
            "pwd_owner": self.pwd_owner_edit.text(),
            "pwd_admin": self.pwd_admin_edit.text(),
            "intro": self.intro_edit.toPlainText().strip(),
            "notice": self.notice_edit.toPlainText().strip(),
            "searchable": self.searchable_check.isChecked(),
            # 「自己」只是界面上的一行（原版也显示），**不写进成员表**：
            # members 会被拿去发邀请 / 发文件 / 单播 C6，把自己放进去等于
            # 给自己发报文，还会把群人数多算一个。
            "members": [ip for ip in self.table.checked_ips()
                        if ip not in self._self_ips],
        }


class EditGroupDialog(QDialog):
    """「修改群资料」—— 514x373，**两栏**，28 个控件。

    比「新建群」多出三个只读字段（群主 / 创建时间 / 群资料最近修改人 +
    修改时间），少了「成员表」（成员管理是另一个窗口）。
    两处文案跟「新建群」**不一样**，别共用常量：
    群主那段少「或修改」、允许搜索那段只到「群公告不可见)」。
    """

    def __init__(self, group: dict, parent: Optional[QWidget] = None):
        super().__init__(parent)
        _use_pixel_font(self)
        self.group = group
        self.setWindowTitle(tr("修改群资料"))
        self.setFixedSize(514, 373)
        self.setModal(True)
        self.setStyleSheet(SMALL_EDIT_QSS)      # 20px 高的框装不下全局的 5px 内边距

        # 左栏
        _label(self, tr("群号码:"), 37, 25, 42)
        self.no_edit = _line(self, 92, 22, 158)
        self.no_edit.setReadOnly(True)
        self.no_edit.setText(str(group.get("no") or ""))
        self.no_edit.setObjectName("groupNoEdit")

        _label(self, tr("群主:"), 49, 54, 30)
        self.owner_edit = _line(self, 91, 51, 158)
        self.owner_edit.setReadOnly(True)
        self.owner_edit.setText(str(group.get("owner") or ""))

        _label(self, tr("群资料最近\n修改人:"), 25, 78, 57, 33)
        self.modified_by_edit = _line(self, 91, 81, 158)
        self.modified_by_edit.setReadOnly(True)
        self.modified_by_edit.setText(str(group.get("modified_by") or ""))

        _label(self, tr("群主密码:"), 25, 112, 56)
        self.pwd_owner_edit = _pwd(self, 92, 109, 158)
        self.pwd_owner_edit.setText(str(group.get("pwd_owner") or ""))
        _hint(self, TEXT_OWNER_HINT_EDIT, 91, 135, 414, 21)

        _label(self, tr("管理员密码:"), 16, 163, 69)
        self.pwd_admin_edit = _pwd(self, 92, 160, 158)
        self.pwd_admin_edit.setText(str(group.get("pwd_admin") or ""))
        _hint(self, TEXT_ADMIN_HINT, 92, 186, 402, 21)

        _label(self, tr("群简介:"), 37, 217, 44)
        self.intro_edit = _multi(self, 91, 214, 164, 60)
        self.intro_edit.setPlainText(str(group.get("intro") or ""))

        # 右栏
        _label(self, tr("群名称:"), 262, 24, 50)
        self.name_edit = _line(self, 331, 22, 164)
        self.name_edit.setText(str(group.get("name") or ""))

        _label(self, tr("创建时间:"), 262, 54, 57)
        self.created_edit = _line(self, 331, 51, 164)
        self.created_edit.setReadOnly(True)
        self.created_edit.setText(str(group.get("created_at") or ""))

        _label(self, tr("修改时间:"), 262, 84, 57)
        self.modified_edit = _line(self, 331, 81, 164)
        self.modified_edit.setReadOnly(True)
        self.modified_edit.setText(str(group.get("modified_at") or ""))

        _label(self, tr("密码确定:"), 262, 109, 62)
        self.pwd_owner2_edit = _pwd(self, 331, 106, 164)
        self.pwd_owner2_edit.setText(str(group.get("pwd_owner") or ""))

        _label(self, tr("密码确定:"), 262, 163, 62)
        self.pwd_admin2_edit = _pwd(self, 331, 160, 164)
        self.pwd_admin2_edit.setText(str(group.get("pwd_admin") or ""))

        _label(self, tr("群公告:"), 262, 214, 50)
        self.notice_edit = _multi(self, 329, 213, 164, 62)
        self.notice_edit.setPlainText(str(group.get("notice") or ""))

        self.searchable_check = QCheckBox(TEXT_SEARCHABLE, self)
        self.searchable_check.setGeometry(38, 283, 227, 20)
        self.searchable_check.setChecked(bool(group.get("searchable")))
        _hint(self, TEXT_SEARCHABLE_HINT_EDIT, 50, 307, 438, 21)

        self.ok_btn = _button(self, tr("确定"), 152, 337)
        self.ok_btn.setDefault(True)
        self.ok_btn.clicked.connect(self._on_ok)
        self.cancel_btn = _button(self, tr("取消"), 320, 337)
        self.cancel_btn.clicked.connect(self.reject)

        self.name_edit.setFocus()

    def _on_ok(self) -> None:
        if not self.name_edit.text().strip():
            QMessageBox.warning(self, self.windowTitle(), TEXT_NEED_NAME)
            self.name_edit.setFocus()
            return
        if self.pwd_owner_edit.text() != self.pwd_owner2_edit.text():
            QMessageBox.warning(self, self.windowTitle(), tr("群主密码两次输入不一致。"))
            return
        if self.pwd_admin_edit.text() != self.pwd_admin2_edit.text():
            QMessageBox.warning(self, self.windowTitle(), tr("管理员密码两次输入不一致。"))
            return
        self.accept()

    def apply_to(self, group: dict, by: str = "") -> None:
        group["name"] = self.name_edit.text().strip()
        group["pwd_owner"] = self.pwd_owner_edit.text()
        group["pwd_admin"] = self.pwd_admin_edit.text()
        group["intro"] = self.intro_edit.toPlainText().strip()
        group["notice"] = self.notice_edit.toPlainText().strip()
        group["searchable"] = self.searchable_check.isChecked()
        groups_mod.stamp(group, by or str(group.get("modified_by") or ""))


class ManageMembersDialog(QDialog):
    """「管理群成员」—— 607x520。

    右侧六个按钮：刷新 / 全选 / 全不选 / 反向选择 /
    「向选择的用户发送加群邀请」/「向选择的用户发送退群消息」，后两个是
    62x59 的**多行**按钮（原版就是这么高，别压成一行）。
    底部是「确定 / 退出」——注意是**退出**不是取消。
    """

    def __init__(self, app, group: dict, parent: Optional[QWidget] = None):
        super().__init__(parent)
        _use_pixel_font(self)
        self.app = app
        self.group = group
        self.setWindowTitle(tr("管理群成员"))
        self.setFixedSize(607, 520)
        self.setModal(True)

        self.table = MemberTable(self)
        self.table.setGeometry(11, 21, 495, 429)

        self.refresh_btn = _button(self, tr("刷新"), 518, 16, 62, 20)
        self.refresh_btn.clicked.connect(self._reload)
        self.all_btn = _button(self, tr("全选"), 518, 70, 62, 20)
        self.all_btn.clicked.connect(lambda: self.table.set_all(True))
        self.none_btn = _button(self, tr("全不选"), 518, 141, 62, 20)
        self.none_btn.clicked.connect(lambda: self.table.set_all(False))
        self.inv_btn = _button(self, tr("反向选择"), 518, 208, 62, 20)
        self.inv_btn.clicked.connect(self.table.invert)
        # 62px 装不下「反向选择」（§2.86）：按文字放宽，右边界留在窗口内
        # ★ 1.9.10：上限从 80 抬到 82 —— 真窗口平台（微软雅黑 9pt）下
        #   「刷新」的 sizeHint 实测 81，卡在 80 就比 sizeHint 少 1px，
        #   `test_member_buttons_are_wide_enough_for_their_text` 在
        #   QT_QPA_PLATFORM=windows 下必红（offscreen 的替代字体量不出这个差）。
        #   518+82=600 仍在 607 宽的窗内，不会顶出右边。
        for btn in (self.refresh_btn, self.all_btn, self.none_btn, self.inv_btn):
            btn.setFixedWidth(min(82, max(62, btn.sizeHint().width())))

        self.invite_btn = _button(self, tr("向选择的\n用户发送\n加群邀请"), 519, 264, 62, 59)
        self.invite_btn.clicked.connect(self._invite)
        self.kick_btn = _button(self, tr("向选择的\n用户发送\n退群消息"), 521, 369, 62, 59)
        self.kick_btn.clicked.connect(self._kick)
        # 多行按钮同样按最长那行放宽（§2.86）
        for btn in (self.invite_btn, self.kick_btn):
            btn.setFixedSize(min(88, max(62, btn.sizeHint().width())), 59)

        # ★ 1.9.69（§2.223）：给右侧两颗多行按钮加一行**操作提示** ——
        #   用户反馈"选了群主还是没反应"，日志显示成员管理开出来了、
        #   但 `_invite` 从没被调用过。这两颗按钮是多行小字，位置又贴着
        #   表格下沿，很容易被当成"标签"而不是按钮。提示写明动作顺序。
        self.hint = QLabel(tr("先勾选左边的人 → 再点「向选择的用户发送加群邀请」"), self)
        self.hint.setGeometry(11, 430, 480, 18)
        self.hint.setStyleSheet("color:#666;")

        note = QLabel(TEXT_MEMBER_NOTE_MANAGE, self)
        note.setGeometry(11, 456, 402, 21)

        self.ok_btn = _button(self, tr("确定"), 174, 484)
        self.ok_btn.setDefault(True)
        # ★★ 1.9.69（§2.223）：用户实测「勾了人 → 点确定 → 什么都没发生」。
        #   原版里「确定」只是关闭，邀请必须点右边那颗多行按钮 —— 但这颗按钮
        #   又小又贴着表格，绝大多数人以为"确定"就是提交。现在：
        #   **确定时，勾了但还不在群里的人，直接发邀请**（与右键那颗按钮同一套实现）。
        self.ok_btn.clicked.connect(self._on_ok)
        self.exit_btn = _button(self, tr("退出"), 321, 484)
        self.exit_btn.clicked.connect(self.reject)

        self._reload()

    def _reload(self) -> None:
        # 表里的对象与「新建群」那张一样，是**当前在线的所有人**：
        # 原版底部那行注释就写着「正使用飞鸽或已设置不允许加入群的用户不可见」。
        # 既有成员预勾选出来，这样「向选择的用户发送加群邀请」才有新人可选；
        # 只列成员的话这个按钮永远加不进人（1.7.10 修）。
        members = list(self.group.get("members") or [])
        rows = member_rows(self.app)
        self.table.fill(rows, set(members))
        # ★ 1.8.21：**没有"还没进群的人"时把按钮置灰并说明原因**。
        #   两台机器的局域网里，唯一的对端本来就在群里 ⇒ 表里只有一行、还是
        #   预勾选的成员。以前按钮照旧可点，用户点了只得到"已向 1 人发送邀请"，
        #   以为功能坏了（实际是"没人可邀"）。灰掉 + tooltip 才不会误导。
        candidates = [r for r in rows if str(r.get("ip") or "") not in members]
        log.info(
            "「成员管理」已打开：表里 %d 行，已在群 %d 人，可邀请候选 %d 人（%s）",
            len(rows), len(members), len(candidates),
            ", ".join(str(r.get("ip") or "") for r in candidates) or "-",
        )
        # ★ 1.9.67（§2.221）：**不再置灰** —— 灰掉的按钮点下去毫无反馈，
        #   用户只会说"没反应"（这也是这次反馈的由来之一）。
        #   保持可点，点的时候把"为什么没发出"说清楚（见 `_invite`）。
        self.invite_btn.setEnabled(True)
        self.invite_btn.setToolTip(
            tr("向勾选的人发送加群邀请")
            if candidates
            else tr("提示：当前在线的人似乎都已在群里；勾选一个不在群里的人再发")
        )

    def _on_ok(self) -> None:
        """「确定」：先对"勾了但还不在群里的人"发邀请，再关窗。"""
        try:
            pending = [
                ip for ip in self.table.checked_ips()
                if ip not in set(self.group.get("members") or [])
            ]
            if pending:
                log.info("确定时发现待邀请 %d 人：%s", len(pending), pending)
                self._send_invites(pending)
        except Exception:                                    # noqa: BLE001
            log.exception("确定时发邀请失败（不影响关窗）")
        self.accept()

    def _invite(self) -> None:
        """「向选择的用户发送加群邀请」—— 真的发 ``0xC5`` 邀请报文（§2.90）。

        ★ 2026-11-06 之前这里**只改本地名单、一条报文都不发**，文案还写着
        "已发送"。当时的依据是"邀请由服务端受理"（README §2.88），但那个前提
        已经被推翻：原版根本没有服务端，邀请就是群主**点对点**把群资料发过去
        （§2.90）。旧实验五次全被丢的真正原因是**冒充群主**（发送者 ≠ 载荷里的
        群主），不是服务端不认。

        ★ 现在两条路一起走：报文发出去 + 本地名单也记上。发失败（对端离线、
        端口不通）会如实说出来，不会假报成功。
        """
        ips = self.table.checked_ips()
        log.info(
            "邀请：勾选 %s；群=%s（gid=%s）；表里 %d 行",
            ips or "（空）", self.group.get("name", ""),
            self.group.get("wire_gid", ""), self.table.rowCount(),
        )
        if not ips:
            QMessageBox.information(self, self.windowTitle(), tr("先勾上要邀请的人。"))
            return
        self._send_invites(ips)

    def _send_invites(self, ips: list[str]) -> None:
        """给 ``ips`` 发加群邀请并把结果说清楚（两颗按钮共用这一份实现）。"""
        # ★ 1.9.67（§2.221）：**先发、成功了再记本地名单**。
        #   以前先 `add_members()` 再发 —— 发失败（对端离线/端口不通）的人
        #   已经进了本地成员表，`_reload()` 就把他算成"已在群里"，
        #   「可邀请候选」变空、按钮被置灰 ⇒ 用户再点"没反应"，也看不出为什么。
        engine = getattr(self.app, "engine", None)
        sent, failed = (0, list(ips))
        if engine is not None:
            try:
                sent, failed = engine.invite_to_group(self.group.get("id", ""), ips)
            except Exception as exc:  # noqa: BLE001 - 邀请失败要说出来，不能静默
                failed = list(ips)
                QMessageBox.warning(
                    self, self.windowTitle(), tr('发送加群邀请失败：{0}').format(exc)
                )
                return
        ok_ips = [ip for ip in ips if ip not in failed]
        added = groups_mod.add_members(self.group, ok_ips) if ok_ips else 0
        self._reload()
        log.info(
            "邀请结果：发出 %d 人（%s），失败 %d 人（%s），本地新增成员 %d",
            sent, ", ".join(ok_ips) or "-", len(failed), ", ".join(failed) or "-", added,
        )
        self._persist_members(added)
        if sent and not failed:
            QMessageBox.information(
                self, self.windowTitle(),
                tr('已向 {0} 人发送加群邀请。\n\n对方客户端会弹出邀请框，他点了「同意」才会真的进群。').format(sent),
            )
        elif sent and failed:
            QMessageBox.information(
                self, self.windowTitle(),
                tr('已向 {0} 人发送加群邀请，{1} 人没发出去：\n').format(sent, len(failed))
                + "\n".join(failed)
                + "\n\n（对方不在线，或端口不通。）",
            )
        else:
            QMessageBox.warning(
                self, self.windowTitle(),
                tr('{0} 人的邀请都没发出去。\n\n请确认对方在线、且双方的端口互通（默认 UDP 2425）。').format(len(ips)),
            )

    def _persist_members(self, added: int) -> None:
        """成员变动要落盘（群表在 settings 里，只有 app 能写）。"""
        emit = getattr(self.app, "groupsChanged", None)
        if emit is not None:
            try:
                emit.emit()
            except Exception:  # noqa: BLE001 - 刷新失败不该拦住邀请
                log.exception("群成员变动后刷新失败")

    def _kick(self) -> None:
        ips = set(self.table.checked_ips())
        log.info("退群：勾选 %s；群=%s", sorted(ips) or "（空）", self.group.get("name", ""))
        if not ips:
            QMessageBox.information(self, self.windowTitle(), tr("先勾上要移出群的人。"))
            return

        # ★★ 1.9.70（§2.224）：**真发报文**。
        #   以前这里只改本地名单 + 弹一句"已向 N 人发送退群消息"，
        #   一条 0xC8 都没发 —— 原版那边当然毫无反应（用户实测两个方向都没动静）。
        engine = getattr(self.app, "engine", None)
        sent, failed = (0, sorted(ips))
        if engine is not None:
            try:
                sent, failed = engine.kick_group_members(
                    self.group.get("id", ""), sorted(ips)
                )
            except Exception as exc:                             # noqa: BLE001
                QMessageBox.warning(
                    self, self.windowTitle(), tr('发送退群消息失败：{0}').format(exc)
                )
                return
        log.info("退群结果：发出 %d 人，失败 %s", sent, failed or "-")
        self._reload()
        self._persist_members(0)

        if sent and not failed:
            QMessageBox.information(
                self, self.windowTitle(),
                tr('已向 {0} 人广播退群通知。\n\n对方客户端会从成员列表里消失，群里会出现一行「xxx 离开了此群」。').format(sent),
            )
        elif sent and failed:
            QMessageBox.information(
                self, self.windowTitle(),
                tr('已向 {0} 人广播退群通知，{1} 人没发出去：\n').format(sent, len(failed))
                + "\n".join(failed),
            )
        else:
            QMessageBox.warning(
                self, self.windowTitle(),
                tr("退群通知一条都没发出去。\n\n"
                "请确认群标识正常、且对方在线（详见 linx.log）。"),
            )


def group_size_text(num_bytes) -> str:
    """群共享窗「大小」列的原版口径：``1KB`` / ``2KB`` / ``1.0MB`` / ``5.1MB``。

    ★ 1.8.28（§2.117）：**逐字读**原版那张表拿到的，四个样本互相印证：

    +-----------------------------+------------+---------------------+
    | 原版显示                    | 实际字节   | 规律                |
    +=============================+============+=====================+
    | ``1KB``                     | 93 B       | ``ceil(93/1024)=1`` |
    | ``2KB``                     | 1078 B     | ``ceil(1.05)=2``    |
    | ``1.0MB``                   | 1096082 B  | 一位小数            |
    | ``5.1MB``                   | 目录递归   | 一位小数            |
    +-----------------------------+------------+---------------------+

    两条容易抄错的地方：

    * **KB 是向上取整**（93 字节显示 1KB、1078 字节显示 2KB），不是四舍五入，
      也不是 ``1.1 KB`` 那种带空格的写法；
    * **没有空格**。局域网那个「所有无密码保护的共享文件」窗是 ``262.5 MB``
      （一位小数 **+ 空格**）、「文件夹」不叫「目录」—— 两个窗的文案/格式
      本来就不同，别互抄（都有截图）。
    """
    try:
        n = int(num_bytes or 0)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return "0KB"
    if n >= 1024 * 1024:
        # ★ 1.8.42 复核：仍是**四舍五入**。曾按 2026-11-16 截图里
        #   ``360Downloads`` 原版 94.1MB / 复刻版 94.2MB 改成截断，立刻被
        #   §2.117 的实测样本 5347737 B ⇒ 5.1MB 判死（截断给 5.0MB）。
        #   那 0.1MB 差来自**数据来源**：复刻版显示的是上次收到的 0x9B 里
        #   缓存的字节数（98762686），原版显示的是它当场重新递归算的目录大小。
        #   目录内容变了，数就变了；收到新的 0x9B 自然一致，不能拿它改算法。
        return "%.1fMB" % (n / 1048576.0)
    return "%dKB" % ((n + 1023) // 1024)


_GROUP_TIME_SHORT = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")


def group_row(entry: dict) -> dict:
    """把一个条目（本机 / ``0x9B`` / ``0x95`` 三个来源）统一成原版那一行。

    ★ 1.8.28（§2.117）原版群共享窗四行的原始列文本（跨进程读 listview 拿的）：

    ::

        HEU_KMS_Activator_v64.0.0 | 目录 | 5.1MB | 2026-07-11 00:06:49 |        |
        习近平：…_共产党员网.pdf   | 文件 | 1.0MB | 2026-10-13 22:26:46 | 6      | 虚拟w10(PC-PEER)172.24.28.89(haha)
        Downloads                 | 目录 | 2KB   | 2026-11-14 14:29:18 |        |
        本机网络.txt               | 文件 | 1KB   | 2014-07-09 10:24:04 | 0      | PC(PC-DEV2)172.24.16.1(PC)

    由此定下四条：

    1. 「类型」= **目录 / 文件**（不是「文件夹」）；
    2. 「大小」= :func:`group_size_text`；
    3. 「修改时间」**带秒**（``HH:MM:SS``，我们以前只到分）；
    4. **目录行的「下载次数」在界面上留空**（原版 listview 读出来只有 4 个
       字段）；但「来自于」两行都有值 —— 2026-11-15 原版窗口截图
       ``_ref/vm_share_now.png`` 里 ``360Downloads`` 那行的来自于照样是
       ``虚拟w10(PC-PEER)172.25.2.50``。

    ★★ 1.8.40（§2.129）：留空**只能在显示层做**，不许在这里抹数据。
       以前这个函数把目录行的 ``downs`` / ``from`` 直接改成 ``""``，而
       :func:`group_share_entries` 的返回值会被存进 ``group["share_entries"]``
       再发进 ``0x9B`` 清单 ⇒ 下载次数永远是 0、来自于永远空白。现在
       ``group_row()`` 一律保留原值，界面留空交给
       :meth:`GroupShareDialog.reload` 按列判断。
    """
    item = dict(entry or {})
    # ★ 1.8.43（§2.134）：原版 ``0x91/0x95`` 解出来的条目用的是 ``dir``（布尔），
    #   本机/``0x9B`` 用的是 ``kind`` 文本 —— 两种都要认。以前只看 ``kind``，
    #   桥接进来的目录（PerfLogs）在用户截图里显示成「文件」。
    is_dir = (
        str(item.get("kind") or "").strip() in ("目录", "文件夹")
        or bool(item.get("dir"))
    )
    item["kind"] = tr("目录") if is_dir else tr("文件")

    if item.get("size_bytes") not in (None, ""):
        size = group_size_text(item.get("size_bytes"))
    elif isinstance(item.get("size"), (int, float)):
        # ``0x91/0x95`` 的 size 是**字节数**；0 也要显示 ``0KB``
        # （原版群共享窗里 inetpub 那行就是 ``0KB``）。
        size = group_size_text(item.get("size"))
    else:
        size = str(item.get("size") or "")
    item["size"] = size

    # ★ 1.8.43：``0x95`` 解出来的 mtime 是 epoch（float），以前直接 ``str()``
    #   就成了 ``1575710092.0`` 摆在「修改时间」列（用户 2026-11-16 截图）。
    stamp = item.get("mtime")
    if isinstance(stamp, (int, float)):
        stamp = (
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(stamp)))
            if stamp else ""
        )
    stamp = str(stamp or "").strip()
    if _GROUP_TIME_SHORT.match(stamp):
        stamp += ":00"            # 远端清单里可能只给到分，补成原版那样带秒
    item["mtime"] = stamp

    # ★ 1.8.43：``0x95`` 解出来的字段叫 ``downloads``，以前只读 ``downs``
    #   ⇒ 下载次数永远 0（原版那两行是 8 / 76）。
    downs = item.get("downs")
    if downs in (None, ""):
        downs = item.get("downloads")
    item["downs"] = str(downs if downs not in (None, "") else "0")
    item["from"] = str(item.get("from") or "")
    return item


def group_share_entries(paths, owner: str) -> list[dict]:
    """群共享路径 → 「群共享文件」窗口那 6 列。

    ★ 这是**每个群自己**的清单，和全局「文件共享」``settings.shared_paths``
    完全无关 —— 原版「群文件共享设置」和「文件共享」是两个对话框（§2.85 ⑪）。
    """
    from ..model import share as share_mod

    out = []
    for path in paths:
        entry = share_mod.item_entry(str(path))
        if entry is None:
            continue
        out.append({
            "name": entry["name"],
            # ★ 1.8.28：「类型」列照原版写 **目录**，不是「文件夹」；
            #   大小、时间、目录行留空规则全在 group_row() 里统一处理。
            "kind": tr("目录") if entry["dir"] else tr("文件"),
            "size": share_mod.human_size(entry["size"]),
            "size_bytes": entry["size"],
            "mtime": time.strftime("%Y-%m-%d %H:%M:%S",
                                   time.localtime(entry["mtime"])),
            "downs": "0",
            "from": owner,
            "path": entry["path"],
        })
    return [group_row(e) for e in out]


class GroupShareSettingsDialog(QDialog):
    """「群文件共享设置」—— 798x499，**每个群一份**，与全局「文件共享」无关。

    取证（§2.85 ⑪）：标题 ``群文件共享设置(支持文件拖放) -- 群名称:
    测试群A (群ID:1143121437)``，列 ``名称 / 类型 / 大小 / 全路径名``，
    按钮 ``增加目录 / 增加文件 / 全选 / 全不选 / 反选 / 删除`` + ``确定 / 退出``。

    ★ 1.8.5 之前「设置我的群共享文件」只弹一句「去 设置→文件共享 里配」，
    那是把**群共享**当成**文件共享**了。原版明确是两套：这里配的目录只属于
    当前群，落在 ``group["share_paths"]``，绝不碰 ``settings.shared_paths``。
    """

    COLUMNS = [tr("名称"), tr("类型"), tr("大小"), tr("全路径名")]
    WIDTHS = [150, 70, 90, 440]

    def __init__(self, parent: Optional[QWidget], group: dict):
        super().__init__(parent)
        _use_pixel_font(self)
        self.group = group
        self.paths: list[str] = [
            str(p) for p in (group.get("share_paths") or []) if str(p).strip()
        ]
        self.setWindowTitle(
            tr('群文件共享设置(支持文件拖放) -- 群名称: {0} (群ID:{1})').format(group.get('name') or '', group.get('no') or group.get('id') or '')
        )
        self.setFixedSize(798, 499)
        self.setModal(True)
        self.setAcceptDrops(True)

        self.table = QTableWidget(0, len(self.COLUMNS), self)
        self.table.setGeometry(10, 10, 778, 396)
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        for i, w in enumerate(self.WIDTHS):
            self.table.setColumnWidth(i, w)

        for text, x, w, slot in (
            ("增加目录", 10, 92, self._add_dir),
            ("增加文件", 110, 92, self._add_files),
            ("全选", 210, 70, self.table.selectAll),
            ("全不选", 288, 70, self.table.clearSelection),
            ("反选", 366, 70, self._invert),
            ("删除", 444, 70, self._delete),
        ):
            btn = _button(self, text, x, 418, w, 23)
            btn.clicked.connect(slot)
        ok = _button(self, tr("确定"), 600, 455, 80, 23)
        ok.clicked.connect(self.accept)
        cancel = _button(self, tr("退出"), 690, 455, 80, 23)
        cancel.clicked.connect(self.reject)
        self._reload()

    # -- 标题里那句「支持文件拖放」要真兑现 --
    def dragEnterEvent(self, event):                 # noqa: N802 - Qt 命名
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):                      # noqa: N802 - Qt 命名
        for url in event.mimeData().urls():
            self._add_path(url.toLocalFile())
        self._reload()
        event.acceptProposedAction()

    def _add_path(self, path: str) -> None:
        path = (path or "").strip()
        if path and os.path.exists(path) and path not in self.paths:
            self.paths.append(path)

    def _add_dir(self) -> None:
        self._add_path(QFileDialog.getExistingDirectory(
            self, tr("选择要共享到这个群的目录")))
        self._reload()

    def _add_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, tr("选择要共享到这个群的文件"))
        for path in paths:
            self._add_path(path)
        self._reload()

    def _delete(self) -> None:
        rows = sorted({i.row() for i in self.table.selectedIndexes()}, reverse=True)
        for r in rows:
            if 0 <= r < len(self.paths):
                self.paths.pop(r)
        self._reload()

    def _invert(self) -> None:
        from PySide6.QtCore import QItemSelectionModel

        flags = QItemSelectionModel.Toggle | QItemSelectionModel.Rows
        model = self.table.model()
        sel = self.table.selectionModel()
        for r in range(self.table.rowCount()):
            sel.select(model.index(r, 0), flags)

    def _reload(self) -> None:
        self.paths = [p for p in self.paths if os.path.exists(p)]
        self.table.setRowCount(0)
        for entry in group_share_entries(self.paths, ""):
            r = self.table.rowCount()
            self.table.insertRow(r)
            for i, key in enumerate(("name", "kind", "size", "path")):
                self.table.setItem(r, i, QTableWidgetItem(str(entry.get(key) or "")))

    def values(self) -> list[str]:
        return list(self.paths)


def _share_kind_icon(kind) -> "QIcon":
    """名称列那颗小图标：文件夹 / 文件（原版截图里两行各有一颗）。"""
    from . import icons

    is_dir = str(kind or "").strip() in ("目录", "文件夹")
    return icons.icon(
        "folder" if is_dir else "file",
        "#c8993c" if is_dir else "#4a7fb5",
        size=16,
    )


def _share_hhmm(entry: dict) -> str:
    """条目修改时间 → ``HH:MM``（``0x96``/``0x93`` 的定位字段）。"""
    m = re.search(r"(\d{2}):(\d{2})(?::\d{2})?$", str(entry.get("mtime") or ""))
    return f"{m.group(1)}:{m.group(2)}" if m else ""


class GroupShareDialog(QDialog):
    """「群共享文件」—— 691x484 客户区，6 列表格 + 6 个按钮。

    取证（§2.85）：标题 ``群共享文件 --- 来自于群: 测试群A (群ID:1143121437)``，
    列是 ``名称(可双击打开目录) / 类型 / 大小 / 修改时间 / 下载次数 / 来自于``，
    按钮是 ``设置我的群共享文件 / 全选 / 全不选 / 刷新 / 下载 / 退出``。

    ★ 1.8.7：清单是**聚合**的 —— 本机在这个群里配的条目 + 群里各人通过
    群通道（``0x9A`` 请求 / ``0x9B`` 清单，§2.103）报来的条目，以及
    **成员的文件共享**（``0x94/0x95``，条目「来自于」带 ``（文件共享）``
    后缀，§2.104）。点「刷新」会先发请求再重填；「下载」真的发起文件请求。
    群共享与全局「文件共享」始终两套，绝不碰 ``settings.shared_paths``。
    """

    COLUMNS = [tr("名称(可双击打开目录)"), tr("类型"), tr("大小"), tr("修改时间"), tr("下载次数"), tr("来自于")]
    # ★★ 1.8.42（§2.131）：按 2026-11-16 原版截图重新量（左右两窗 3 倍放大
    #   后逐列读分隔线，再按 666/992 折算回 691 客户区）：
    #   名称 160、类型 52、大小 62、修改时间 129、下载次数 60、来自于 220。
    #   合计 683 > 表格 666 ⇒ **和原版一样会出现水平滚动条**（原版截图底部
    #   那对 < > 箭头就是它）。旧值 [150,62,74,132,66,180] 合计 664 刚好填满，
    #   反而没有滚动条；类型/大小/下载次数也偏宽、来自于偏窄。
    WIDTHS = [160, 52, 62, 129, 60, 220]

    def __init__(self, parent: Optional[QWidget], group: dict, app=None):
        super().__init__(parent)
        _use_pixel_font(self)
        self.group = group
        self.app = app
        self.setWindowTitle(
            tr('群共享文件 --- 来自于群: {0} (群ID:{1})').format(group.get('name') or '', group.get('no') or group.get('id') or '')
        )
        self.setFixedSize(691, 484)
        self.setModal(False)

        self.table = QTableWidget(0, len(self.COLUMNS), self)
        # 高度让出 27px 给下面那行说明（1.8.34）。原版是 431，但原版没有这行字。
        self.table.setGeometry(11, 12, 666, 404)
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        for i, w in enumerate(self.WIDTHS):
            self.table.setColumnWidth(i, w)
        # ★ 1.8.42：原版单元格**单行不换行**，超长文本直接截断，行高固定 20px。
        #   旧实现让「来自于」「名称」折成 2~3 行，行高被撑到 40px，六行占了
        #   大半张表；原版同样六行只占上方一小条，下面全是空白（见对照截图）。
        self.table.setWordWrap(False)
        # ★★ 1.9.10：``QHeaderView.minimumSectionSize`` 默认是 **23**（按字体算的），
        #   先设 20 会被它夹回 23 —— 实测真窗口平台 ``defaultSectionSize()`` 就是
        #   23，``test_group_share_view_matches_original_pixels`` 在
        #   ``QT_QPA_PLATFORM=windows`` 下报 `23 != 20`（offscreen 的替代字体
        #   算出来正好 20，所以一直没暴露）。**必须先放开最小值再设行高**。
        self.table.verticalHeader().setMinimumSectionSize(1)
        self.table.verticalHeader().setDefaultSectionSize(20)
        self.table.setIconSize(QSize(16, 16))

        # ★ 1.8.34：**如实说明读不到的原因**。
        #   用户反复问"为什么原版共享的目录我这里看不到"，答案不是"还没做"，
        #   而是原版的群共享清单请求（0x9A）用了一把**只存在于它进程里**的
        #   密钥（§2.115，2026-11-14 又用 166 组候选密钥复核过，全不对）。
        #   与其让窗口空着让人猜，不如把这行话摆在表下面。
        self.hint = QLabel(self)
        self.hint.setGeometry(11, 419, 666, 22)
        self.hint.setStyleSheet("color:#888;")
        self.hint.setVisible(False)

        self.setting_btn = _button(self, tr("设置我的群共享文件"), 11, 450, 128, 23)
        # 9pt 下这行字约 122px；留一点余量，别让末尾「件」被切掉。
        self.setting_btn.setFixedWidth(
            max(128, self.setting_btn.sizeHint().width())
        )
        self.setting_btn.clicked.connect(self._settings)
        self.all_btn = _button(self, tr("全选"), 159, 451, 63)
        self.all_btn.clicked.connect(lambda: self.check_all(True))
        self.none_btn = _button(self, tr("全不选"), 254, 451, 63)
        self.none_btn.clicked.connect(lambda: self.check_all(False))
        self.refresh_btn = _button(self, tr("刷新"), 371, 451, 63)
        # ★ 1.8.7：刷新不只是重画本地表 —— 先向群里要一次清单再重填。
        self.refresh_btn.clicked.connect(self._refresh)
        self.down_btn = _button(self, tr("下载"), 474, 451, 63)
        self.down_btn.clicked.connect(self._download)
        self.exit_btn = _button(self, tr("退出"), 572, 451, 63)
        self.exit_btn.clicked.connect(self.close)

        # 双击目录后的层级栈（根层为空），见 :meth:`_on_double_click`。
        self._levels: list[dict] = []
        self.table.itemDoubleClicked.connect(self._on_double_click)
        # 对端回某一层的清单时重画（长生命周期信号**不用 lambda**）。
        sig = getattr(getattr(self, "app", None), "shareListChanged", None)
        if sig is not None and hasattr(sig, "connect"):
            try:
                sig.connect(self._on_share_list)
            except Exception:                  # noqa: BLE001
                log.exception("连接共享清单信号失败")
        self.reload()

    def bind(self, group: dict) -> None:
        """非模态单例复用：换群时重绑数据、回到根层再刷新（§2.131）。"""
        self.group = group
        self.setWindowTitle(
            tr('群共享文件 --- 来自于群: {0} (群ID:{1})').format(group.get('name') or '', group.get('no') or group.get('id') or '')
        )
        self._levels.clear()
        self.reload()

    def _status(self, text: str, error: bool = False) -> None:
        """提示写在表格下方那行，**不弹模态框**（1.8.40，§2.129）。

        用户原话「点下载，不要弹这个提示框行吗，界面都卡住了」：
        ``QMessageBox`` 是模态的，会阻塞事件循环直到点 Ok。按用户一贯偏好，
        错误 / 提示都放界面下方，失败用红字；:meth:`reload` 会把颜色复位成灰。
        """
        self.hint.setText(text)
        self.hint.setStyleSheet("color:#c62828;" if error else "color:#888;")
        self.hint.setVisible(True)

    def _engine(self):
        return getattr(self.app, "engine", None) if self.app is not None else None

    def _refresh(self) -> None:
        """「刷新」= 向群里发一次 0x9A **和**每个成员的 0x94，然后重填表格。

        ★ 1.8.16（§2.104）：0x9A 对原版是死路（密钥解不开），真正能拿到
        内容的是 0x94/0x95 明文通道，两腿都发（分流在 engine 里）。
        """
        engine = self._engine()
        if engine is not None and hasattr(engine, "request_group_share"):
            try:
                engine.request_group_share(self.group["id"])
            except Exception:                  # noqa: BLE001 - 打包版槽异常静默
                log.exception("请求群共享清单失败")
        self.reload()

    def reload(self) -> None:
        """重画表格：根层 = 本机 + 群友的聚合清单；进目录后 = 那一层的内容。

        ★ 1.8.42（§2.131）：原版**双击目录行就进去看明细**，进去后第一行
          是 ``..`` 退回上层，还能勾多个文件/子目录一起下载。这里按层级栈
          切换数据来源，表结构、列口径、复选框规则一律不变。
        """
        self.table.setRowCount(0)
        engine = self._engine()
        level = self._levels[-1] if self._levels else None
        if level is None:
            entries = list(self.group.get("share_entries") or [])
            if engine is not None and hasattr(engine, "group_share_entries"):
                try:
                    entries = list(engine.group_share_entries(self.group["id"]))
                except Exception:                  # noqa: BLE001
                    log.exception("聚合群共享清单失败，退回本机条目")
        else:
            entries = self._level_entries(level, engine)
        self._entries = [group_row(e) for e in entries if isinstance(e, dict)]
        # 别人报来的条目 = 带 ``ip`` 的那些（本机条目不填 ip）
        remote = [e for e in entries if isinstance(e, dict) and str(e.get("ip") or "").strip()]
        if level is not None:
            self._entries.insert(0, group_row({
                "name": "..", "kind": "目录", "size": "", "mtime": "",
                "downs": "", "from": "", "up": True,
            }))
        self.hint.setStyleSheet("color:#888;")   # 1.8.40：清掉上一次的红字状态
        if level is not None:
            self.hint.setText(
                tr('「{0}」里的内容 —— 双击第一行的「..」回到上层；勾选多行可一起下载').format(level.get('rel') or '..')
            )
            self.hint.setVisible(True)
        else:
            # ★ 1.8.35（§2.123）：文案分两种，都要**可操作**。
            probe = False
            try:
                probe = bool(engine is not None and engine.has_group_share_probe())
            except Exception:                  # noqa: BLE001 - 打包版槽异常静默
                probe = False
            self.hint.setText(
                tr("还没收到原版的清单，点「刷新」向群里再问一次")
                if not probe else
                tr("已按原版口径问过，正在等它回清单（原版回了才会出现在这张表里）")
            )
            self.hint.setVisible(not remote)
        for entry in self._entries:
            # ★ 1.8.41（§2.130）：远端 0x9B 报来的 / 缓存恢复的条目**也要过
            #   一遍 group_row()**。这里只改显示用的副本，self._entries 原样
            #   保留（「下载」还要用里面的 seq / ip / index）。
            row = group_row(entry)
            r = self.table.rowCount()
            self.table.insertRow(r)
            for i, key in enumerate(("name", "kind", "size", "mtime", "downs", "from")):
                text = str(row.get(key) or "")
                # ★ 1.8.40：目录行「下载次数」按原版留空 —— **只在显示层**。
                if key == "downs" and str(row.get("kind") or "") == "目录":
                    text = ""
                cell = QTableWidgetItem(text)
                if i == 0:
                    # 原版这一格是「复选框 + 文件/文件夹小图标」两样都有。
                    cell.setIcon(_share_kind_icon(row.get("kind")))
                    # ★ 1.8.28：「下载」认的是行首复选框，不是选中行。
                    #   ``..`` 只是导航行，不许勾选（勾了也发不出去）。
                    if not entry.get("up"):
                        cell.setFlags(cell.flags() | Qt.ItemIsUserCheckable)
                        cell.setCheckState(Qt.Unchecked)
                self.table.setItem(r, i, cell)

    def _level_entries(self, level: dict, engine) -> list[dict]:
        """把某一层的共享明细（本机 / 0x95 回包）统一成群共享表的 7 键形状。"""
        ip = str(level.get("ip") or "").strip()
        rel = str(level.get("rel") or "")
        if not ip:
            raw = list(engine.share_children(rel)) if engine is not None else []
            source = "local"
        else:
            raw = list(engine.share_list_of(ip)) if engine is not None else []
            source = str(level.get("source") or share_mod.SHARE_SRC_ORIG)
        who = str(level.get("from") or "")
        out: list[dict] = []
        for e in raw:
            if not isinstance(e, dict):
                continue
            is_dir = bool(e.get("dir")) or str(e.get("kind") or "") in ("目录", "文件夹")
            mtime = e.get("mtime")
            if isinstance(mtime, (int, float)) and mtime:
                mtime = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(mtime)))
            out.append({
                "name": str(e.get("name") or ""),
                "kind": tr("目录") if is_dir else tr("文件"),
                "size_bytes": int(e.get("size") or e.get("size_bytes") or 0),
                "mtime": str(mtime or ""),
                "downs": str(e.get("downloads") or e.get("downs") or "0"),
                "from": who,
                "ip": ip,
                "source": source,
                "index": int(e.get("index") or 0),
            })
        return out

    def _on_share_list(self, ip: str, entries: list) -> None:
        """对端回了某一层的清单 —— 只对当前这一层生效（根层不用它）。"""
        if not self._levels:
            return
        if str(self._levels[-1].get("ip") or "").strip() != str(ip or "").strip():
            return
        self.reload()

    def _on_double_click(self, item: QTableWidgetItem) -> None:
        """双击：``..`` 退回上层 / 目录进去看明细 / 文件直接发起下载。"""
        r = item.row()
        if r < 0 or r >= len(self._entries):
            return
        entry = self._entries[r]
        if entry.get("up"):
            self._levels.pop()
            self.reload()
            return
        if str(entry.get("kind") or "") != "目录":
            ip = str(entry.get("ip") or "").strip()
            if not ip:
                self._status(
                    "这是本机自己的共享条目，全路径在「设置我的群共享文件」里。",
                    error=True,
                )
                return
            head = self.table.item(r, 0)
            if head is not None:
                head.setCheckState(Qt.Checked)
            self._download()
            return
        self._enter_dir(entry)

    def _enter_dir(self, entry: dict) -> None:
        """进一层：本机直接列盘，远端走 ``0x96``/私有 ``0x7E`` 请它回清单。"""
        engine = self._engine()
        ip = str(entry.get("ip") or "").strip()
        name = str(entry.get("name") or "").strip()
        if not name or engine is None:
            return
        parent = self._levels[-1] if self._levels else None
        rel = (name if parent is None
               else "%s\\%s" % (str(parent.get("rel") or ""), name))
        index = int(entry.get("index") or entry.get("seq") or 0)
        hhmm = _share_hhmm(entry)
        node = {
            "name": name, "ip": ip, "rel": rel,
            "source": str(entry.get("source") or (share_mod.SHARE_SRC_ORIG if ip else "local")),
            "index": index, "hhmm": hhmm,
            "from": str(entry.get("from") or ""),
        }
        if ip:
            # 对端回的是**那一层**的清单，先清掉上一层，否则两层混在一张表。
            try:
                engine.clear_share_list(ip)
            except Exception:                  # noqa: BLE001
                log.exception("清空对端共享清单失败")
            ok = False
            if hasattr(engine, "request_share_open_dir"):
                ok = engine.request_share_open_dir(ip, index, hhmm, rel)
            if not ok and hasattr(engine, "request_share_dir"):
                ok = engine.request_share_dir(ip, rel)
            if not ok:
                self._status("对方不在线，没能打开这个目录。", error=True)
                return
        else:
            # 本机目录：只验一下能不能列，空目录也照样进去（表里有 ``..``）。
            try:
                engine.share_children(rel)
            except Exception:                  # noqa: BLE001
                log.exception("列出本机共享子目录失败")
        self._levels.append(node)
        self.reload()

    def checked_rows(self) -> list[int]:
        """勾上复选框的行号（``..`` 导航行永远排除）。

        ★ 判据必须看 ``checkState``，不是 ``selectedRows()`` —— 原版那个窗口
          是 ``LVS_EX_CHECKBOXES``，下载只认 ``LVM_GETITEMSTATE & 0xF000
          == 0x2000``（§2.117 实证）。
        """
        rows = []
        for r in range(self.table.rowCount()):
            if r < len(self._entries) and self._entries[r].get("up"):
                continue
            item = self.table.item(r, 0)
            if item is not None and item.checkState() == Qt.Checked:
                rows.append(r)
        return rows

    def check_all(self, on: bool = True) -> None:
        state = Qt.Checked if on else Qt.Unchecked
        for r in range(self.table.rowCount()):
            item = self.table.item(r, 0)
            if item is not None:
                item.setCheckState(state)

    def _owner_name(self) -> str:
        if self.app is None:
            return "我"
        # §2.113：群主名（"来自于"列）也走用户名→登录名
        return str(
            getattr(self.app.settings, "display_name", "")
            or getattr(self.app.settings, "user_name", "")
            or "我"
        )

    def _settings(self) -> None:
        dlg = GroupShareSettingsDialog(self, self.group)
        if dlg.exec() != QDialog.Accepted:
            return
        paths = dlg.values()
        # ★ 只写**这个群**的字段，不动 settings.shared_paths（全局文件共享）。
        self.group["share_paths"] = list(paths)
        self.group["share_entries"] = group_share_entries(paths, self._owner_name())
        if self.app is not None:
            try:
                self.app.update_settings(
                    chat_groups=[dict(g) for g in self.app.engine.groups()]
                )
                self.app.groupsChanged.emit()
                # ★ 1.8.7：设置完**立刻**把清单通告到群里（0xAC），
                #   别等对方来问 —— 否则"我设置了，对方看不见"。
                engine = getattr(self.app, "engine", None)
                if engine is not None and hasattr(engine, "announce_group_share"):
                    engine.announce_group_share(self.group["id"])
            except Exception:                      # noqa: BLE001 - 落盘失败不该吞掉界面
                log.exception("群共享设置落盘/通告失败")
        self.reload()

    def _download(self) -> None:
        """「下载」认**行首复选框**（原版姿势，§2.117）。

        ★ 2026-11-14 用户纠正："要选中群共享文件前面的复选框再点下载" —— 我
          先按"选中行"抓了两轮包，原版一次都没动，白抓。

        两条腿：

        * 条目来自**群通道** ``0x9B``（有 ``seq``）⇒ 发 ``0x9C`` 点名要
          （``<gid>**<序号>_<时:分>``），共享方回一条普通文件邀约，接收区接；
        * 条目来自 ``0x95`` 文件共享（没有序号）⇒ 退回按名字要，别报错。
        """
        rows = self.checked_rows()
        if not rows:
            self._status("先勾选要下载的文件。", error=True)
            return
        engine = self._engine()
        entries = getattr(self, "_entries", None) or []
        sent = mine = failed = 0
        for r in rows:
            if r >= len(entries):
                continue
            item = entries[r]
            ip = str(item.get("ip") or "").strip()
            if not ip:
                mine += 1             # 本机自己的条目，路径就在设置窗里
                continue
            if engine is None:
                failed += 1
                continue
            try:
                # ★ 1.8.42：进过目录后，表里是 ``0x95`` 的明细（有 index、
                #   没有群通道的 seq）⇒ 下载走原版 ``0x93`` 点名，不是 ``0x9C``。
                #   目录行也允许勾：原版会把整棵目录树发过来（§2.84）。
                if (self._levels and item.get("index") is not None
                        and hasattr(engine, "request_share_download")):
                    child = str(item.get("name") or "").strip()
                    if engine.request_share_download(
                        ip, int(item.get("index") or 0), _share_hhmm(item), child
                    ):
                        sent += 1
                    else:
                        failed += 1
                    continue
                if item.get("seq") is not None and hasattr(
                    engine, "request_group_share_download"
                ):
                    if engine.request_group_share_download(self.group["id"], item):
                        sent += 1
                    else:
                        failed += 1
                    continue
                name = str(item.get("name") or "").strip()
                if not name:
                    failed += 1
                    continue
                if hasattr(engine, "request_share_file"):
                    engine.request_share_file(ip, name)
                else:
                    engine.request_share_list(ip)
                sent += 1
            except Exception:                  # noqa: BLE001
                log.exception("群共享下载请求失败")
                failed += 1
        if sent:
            # ★★ 1.8.40（§2.129）：**不弹 QMessageBox**。模态框会把整个界面
            #   卡住（用户实测「界面都卡住了」），而且原版点完下载是直接关窗的。
            #   成功信息只进 linx.log，进度去接收区看，别让用户多点一次 Ok。
            log.info(
                "群共享下载：已向 %d 位群友发起文件请求，接收区会显示进度", sent
            )
            # ★ 1.8.29：**发完就把窗关掉** —— 原版就是这样（这也是"下载完那窗
            #   自己关、句柄每轮现查"那条取证实测的来源）。以前我们留着不关，
            #   用户还得自己点「退出」。
            self.close()
        elif mine:
            self._status(
                "勾选的都是本机自己的共享条目，全路径在「设置我的群共享文件」里。",
                error=True,
            )
        else:
            self._status(
                "请求没发出去：对方的群共享清单没报到本机（或已离线）。",
                error=True,
            )
