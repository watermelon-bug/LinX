"""查看聊天记录 —— **照原版布局重做**（§2.74）。

原版（飞秋 3.0.0.1）的「查看聊天记录」是一个"左表右记录 + 分页 + 一排按钮"
的窗口，用户要求样式与功能严格对齐，所以这里不再用"筛选条 + 单页列表"那套：

::

    ┌ 查看聊天记录 ────────────────────────────────────────────┐
    │ ┌用户名 │主机      │登录名┐ ┌ 记录区（可放图）──────────┐ │
    │ │haha   │DESKTOP-SG7│ haha │ │ 2026-10-25   ← 日期头     │ │
    │ │...                      │ │ haha 21:41:26             │ │
    │ └─────────────────────────┘ └───────────────────────────┘ │
    │              [首页][上页][下页][尾页] 当前第 1/1 页 到第[1]页│
    │ ☑ 上面列表中以用户标识(MAC)进行合并显示 ☐ 不显示图片内容…  │
    │ [删除日志][刷新][修复日志文件][整理图像文件][导出][导入]    │
    │ 查找内容:[______][查找][关闭]                              │
    └───────────────────────────────────────────────────────────┘

与原版的差异（数据层不同，不是样式问题）：

* 原版把每个用户写成 ``Log\\log(<名字>).txt``，一天一个文件，所以它的"页"天然
  就是**一天**；我们存 SQLite，这里**沿用"一页 = 一天"**，行为对得上。
* 但正因为它一天一个文件、不写日期也认得出是哪天，我们只有一页一页翻，
  **顶上补一行日期头**（用户要求："历史聊天记录跨日了要显示日期"，§2.78）。
* 「修复日志文件」原版是修补 txt；这里映射成 ``PRAGMA integrity_check`` + ``VACUUM``。
* 「整理图像文件」原版是整理 Log 下的散图；这里映射成**把丢失的图片路径找回来**
  （按文件名换后缀、再查传输表），非破坏性。
* 原版按 **MAC** 合并同一台机器的多个用户名；我们没有 MAC，用**主机名**近似。
* 打开窗口（以及切用户、点刷新）时**直接停在最后一页**，也就是最近聊到的那天
  —— 用户要求"查看历史聊天记录应该默认定位到最后一页"（§2.81）。

窗口是**非模态独立窗口**（§2.74）：开着记录也能点回聊天窗。
"""

from __future__ import annotations

import os
import time
from collections import OrderedDict
from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QImage,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
    QTextImageFormat,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ..model.message import Direction, Message, MessageKind
from ..model.notice import receive_done_text
from ..protocol.inline_image import split_marker
from ..protocol.richtext import strip_markup
from ..store.history import export_messages_to_text
from .theme import Palette
from .widgets import _hide_spin_buttons
from ..i18n import tr, TrTable

#: 一个对端最多读进来多少条（再大就不是局域网聊天记录了）
MAX_MESSAGES = 20_000

#: 认作"图片"的后缀（决定记录区是画图还是写一行文件名）
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp", ".img")

#: 记录行头（"haha 21:41:26"）的颜色 —— 原版逐像素采样 RGB(0,130,66)
_HEAD_GREEN = "#008242"

#: 系统提示（ⓘ 已开始接收 / 接收完成 / 已删除…）的颜色，与聊天区同一个蓝（§2.79）
_NOTICE_BLUE = "#2159DE"

#: 记录区里图片的最大显示尺寸（原版是一张挨一张的小图，两张并排占不满一行）
_IMAGE_MAX_W = 160
_IMAGE_MAX_H = 120

#: 左边那张表的列宽（原版实测：表宽 272，三列 101/99/69）
_COLUMNS = TrTable(((tr("用户名"), 101), (tr("主机"), 99), (tr("登录名"), 70)))


class HistoryViewer(QDialog):
    """「查看聊天记录」窗口（原版布局，§2.74）。"""

    def __init__(
        self,
        app,
        peer_ip: Optional[str] = None,
        *,
        palette: Palette,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.app = app
        self.palette = palette
        self.peer_ip = peer_ip
        self.history = app.engine.history

        #: 当前选中行覆盖的 IP（合并显示时一行可能对应多个 IP）
        self._row_ips: list[str] = []
        #: 当前选中行的全部消息（升序）
        self._all: list[Message] = []
        #: 分页单位：日期字符串，一天一页（照原版）
        self._days: list[str] = []
        self._page = 1
        #: 下一次 :meth:`_load_user` 是否直接跳到**最后一页**（§2.81）。
        #: 用户要求"查看历史聊天记录应该默认定位到最后一页" —— 打开窗口、
        #: 切换左边用户、点刷新，都算"重新看这批记录"，一律落到最新的那天。
        self._follow_last = True

        self.setWindowTitle(tr("查看聊天记录"))
        self.resize(820, 600)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(6)

        # ---- 左表 +（右记录 + 分页）----
        # §2.74 原版像素实测（812x600 窗口）：
        #   左表 x12..283（宽 272，列 101/99/69）、y39..501
        #   记录区 x295..781、y39..477；**分页行在记录区正下方**（高 24）
        #   ⇒ 左表一直延伸到底（比分页行低 24px），所以分页必须放进右列，
        #     而不是整窗一行 —— 否则左表会被截短，比例全歪。
        split = QSplitter(Qt.Horizontal)
        split.setChildrenCollapsible(False)
        split.setHandleWidth(8)

        self.user_table = QTableWidget(0, len(_COLUMNS))
        self.user_table.setHorizontalHeaderLabels([c for c, _ in _COLUMNS])
        self.user_table.verticalHeader().setVisible(False)
        self.user_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.user_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.user_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.user_table.setWordWrap(False)
        # 原版这张表行高只有 13px（Win32 列表控件的紧凑行距），Qt 默认 22px
        # 会把三行撑成一大片白；取 20px 折中：接近原版，又不至于挤在一起。
        self.user_table.verticalHeader().setDefaultSectionSize(20)
        header = self.user_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setHighlightSections(False)
        for index, (_, width) in enumerate(_COLUMNS):
            self.user_table.setColumnWidth(index, width)
        self.user_table.itemSelectionChanged.connect(self._on_user_changed)
        split.addWidget(self.user_table)

        right = QWidget()
        right_box = QVBoxLayout(right)
        right_box.setContentsMargins(0, 0, 0, 0)
        right_box.setSpacing(4)

        self.browser = QTextBrowser()
        self.browser.setOpenLinks(False)
        right_box.addWidget(self.browser, 1)

        # ---- 分页（照原版紧贴记录区下沿、右对齐）----
        pager = QHBoxLayout()
        pager.setSpacing(5)
        pager.addStretch(1)
        self._first_btn = self._pager_button(pager, "首 页", self.page_first)
        self._prev_btn = self._pager_button(pager, "上 页", self.page_prev)
        self._next_btn = self._pager_button(pager, "下 页", self.page_next)
        self._last_btn = self._pager_button(pager, "尾 页", self.page_last)

        self.page_label = QLabel(tr("当前第 1/1 页"))
        pager.addWidget(self.page_label)

        pager.addWidget(QLabel(tr("到第")))
        self.page_spin = QSpinBox()
        self.page_spin.setRange(1, 1)
        self.page_spin.setFixedWidth(52)
        self.page_spin.setAlignment(Qt.AlignRight)
        # ★ 全局 QSS 的 `QSpinBox{padding:5px 8px}` + 两个 16px 子按钮会把
        #   编辑区压成 **11px**（windows 实测；offscreen 38px），数字整块看不见
        #   （§2.81）。翻页已经有首/上/下/尾四颗按钮，箭头是多余的 ⇒ 按 widgets
        #   里那套现成做法把两个子按钮压成 0，编辑区拿到整宽 52px。
        _hide_spin_buttons(self.page_spin)
        self.page_spin.valueChanged.connect(self._on_spin_page)
        pager.addWidget(self.page_spin)
        pager.addWidget(QLabel(tr("页")))
        right_box.addLayout(pager)

        split.addWidget(right)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setSizes([272, 508])
        root.addWidget(split, 1)

        # ---- 两个勾选项（照原版）----
        checks = QHBoxLayout()
        checks.setSpacing(14)
        self.merge_check = QCheckBox(tr("上面列表中以用户标识(MAC)进行合并显示"))
        self.merge_check.setChecked(True)
        self.merge_check.toggled.connect(lambda _=False: self.reload())
        checks.addWidget(self.merge_check)

        self.hide_images = QCheckBox(tr("不显示图片内容,可提高显示速度,减少内存"))
        self.hide_images.toggled.connect(lambda _=False: self._render())
        checks.addWidget(self.hide_images)
        checks.addStretch(1)
        root.addLayout(checks)

        # ---- 按钮行（照原版顺序）----
        row = QHBoxLayout()
        row.setSpacing(5)
        for text, slot in (
            ("删除日志", self.delete_log),
            ("刷新", self.reload),
            ("修复日志文件", self.repair_log),
            ("整理图像文件", self.tidy_images),
            ("导出", self.export),
            ("导入", self.import_log),
        ):
            btn = QPushButton(text)
            btn.clicked.connect(slot)
            row.addWidget(btn)
        # 原版这一排是「六颗按钮 + 一段弹性空白 + 查找内容: [定宽框] 查找 关闭」：
        # 窗口变宽时多出来的宽度全落在这段空白里（实测原版"导入"到"查找内容:"
        # 之间有 47px 空当，而查找框到"关闭"是紧贴右沿的）。
        row.addStretch(1)
        row.addWidget(QLabel(tr("查找内容:")))
        self.find_edit = QLineEdit()
        self.find_edit.setFixedWidth(150)
        self.find_edit.returnPressed.connect(self.find_next)
        row.addWidget(self.find_edit)
        find_btn = QPushButton(tr("查找"))
        find_btn.clicked.connect(self.find_next)
        row.addWidget(find_btn)
        close_btn = QPushButton(tr("关闭"))
        close_btn.clicked.connect(self.close)
        row.addWidget(close_btn)
        root.addLayout(row)

        # ★ 原版这排按钮实测高 26px（"删除日志"那颗 y541..567），主题默认的
        #   6px 上下留白会撑到 32px，整排就显得比原版胖一圈。**只在这个窗口里**
        #   收紧，不动全局 QSS（§2.68：全局改动影响面太大）。
        #   顺带把表格的选中行/表头字色钉成原版那种"深字 + 实心蓝选中条"：
        #   全局 QSS 只给 QTreeWidget/QListWidget 写了 :selected，QTableWidget
        #   掉回调色板 ⇒ 窗口没激活时选中行是一抹极浅的灰，看不出选了谁。
        self.setStyleSheet(
            "QPushButton { padding: 3px 11px; min-height: 16px; }"
            "QPushButton#pagerBtn { padding: 0px 6px; }"
            "QLineEdit, QSpinBox { padding: 2px 4px; min-height: 16px; }"
            "QHeaderView::section { color: %s; padding: 4px 6px; }"
            "QTableWidget::item:selected { background-color: %s; color: %s; }"
            % (palette.text, palette.primary, palette.on_primary_c)
        )

        self.reload()

    # ------------------------------------------------------------------
    # 构造小工具
    # ------------------------------------------------------------------

    @staticmethod
    def _pager_button(layout: QHBoxLayout, text: str, slot) -> QPushButton:
        btn = QPushButton(text)
        # 原版分页那四颗是 42x19 的小按钮，明显比底下一排矮
        btn.setObjectName("pagerBtn")
        btn.setFixedHeight(20)
        btn.clicked.connect(slot)
        layout.addWidget(btn)
        return btn

    # ------------------------------------------------------------------
    # 左表
    # ------------------------------------------------------------------

    def reload(self) -> None:
        """重建左边的用户表，再按当前选中加载记录。"""
        keep = self._row_ips or ([self.peer_ip] if self.peer_ip else [])
        rows = self._build_rows()
        self.user_table.blockSignals(True)
        self.user_table.setRowCount(len(rows))
        for index, (ips, name, host, login) in enumerate(rows):
            for col, text in enumerate((name, host, login)):
                item = QTableWidgetItem(text)
                if col == 0:
                    # 行与 IP 的对应关系挂在表项上，选中时直接取（合并显示一行可含多个 IP）
                    item.setData(Qt.UserRole, ips)
                self.user_table.setItem(index, col, item)
        self.user_table.blockSignals(False)

        target = -1
        for index, (ips, *_rest) in enumerate(rows):
            if keep and any(ip in keep for ip in ips):
                target = index
                break
        if target < 0 and rows:
            target = 0
        if target >= 0:
            self.user_table.selectRow(target)
        else:
            self._row_ips = []
            self._all = []
            self._days = []
            self._render()

    def _build_rows(self) -> list[tuple[list[str], str, str, str]]:
        """``[(ips, 用户名, 主机, 登录名), ...]``，顺序按最近活跃倒序。

        ``merge_check`` 勾上时按**主机名**把同一台机器的多个用户名并成一行
        （原版是按 MAC 合并；消息里没有 MAC，用主机名近似）。
        """
        peers = {p.ip: p for p in self.history.load_peers()}
        groups: "OrderedDict[str, list[dict]]" = OrderedDict()
        for info in self.history.message_peers():
            ip = info["peer_ip"]
            peer = peers.get(ip)
            name = (peer.display_name if peer else "") or info.get("name") or ip
            host = (peer.host if peer else "") or info.get("host") or ""
            login = peer.login_name if peer else ""
            info.update({"ip": ip, "name": name, "host": host, "login": login})
            key = host if (self.merge_check.isChecked() and host) else ip
            groups.setdefault(key, []).append(info)

        rows: list[tuple[list[str], str, str, str]] = []
        for members in groups.values():
            # 合并时取最近活跃的那个名字当行标题
            head = members[0]
            ips = [m["ip"] for m in members]
            rows.append((ips, head["name"], head["host"], head["login"]))
        return rows

    def _on_user_changed(self) -> None:
        index = self.user_table.currentRow()
        if index < 0:
            self._row_ips = []
        else:
            # 行里的 IP 存在表项里（userRole），避免再查一次库
            cell = self.user_table.item(index, 0)
            self._row_ips = list(cell.data(Qt.UserRole) or []) if cell else []
        self._follow_last = True
        self._load_user()

    # ------------------------------------------------------------------
    # 右记录区
    # ------------------------------------------------------------------

    def _load_user(self) -> None:
        messages: list[Message] = []
        for ip in self._row_ips:
            messages.extend(self.history.recent_messages(ip, limit=MAX_MESSAGES))
        messages.sort(key=lambda m: m.timestamp)
        self._all = messages

        days: list[str] = []
        for msg in messages:
            day = time.strftime("%Y-%m-%d", time.localtime(msg.timestamp))
            if not days or days[-1] != day:
                days.append(day)
        self._days = sorted(set(days))
        if self._follow_last:
            # 默认看最新的那一天（一天一页，尾页 = 最近一次聊到的那天）
            self._page = len(self._days) or 1
            self._follow_last = False
        else:
            self._page = max(1, min(self._page, len(self._days) or 1))
        self._render()

    def _messages_of_page(self) -> list[Message]:
        if not self._days:
            return []
        day = self._days[self._page - 1]
        return [
            m
            for m in self._all
            if time.strftime("%Y-%m-%d", time.localtime(m.timestamp)) == day
        ]

    def _render(self) -> None:
        p = self.palette
        total_pages = max(1, len(self._days))
        self.page_label.setText(tr('当前第 {0}/{1} 页').format(self._page, total_pages))
        self.page_spin.blockSignals(True)
        self.page_spin.setRange(1, total_pages)
        self.page_spin.setValue(self._page)
        self.page_spin.blockSignals(False)
        for btn, enabled in (
            (self._first_btn, self._page > 1),
            (self._prev_btn, self._page > 1),
            (self._next_btn, self._page < total_pages),
            (self._last_btn, self._page < total_pages),
        ):
            btn.setEnabled(enabled)

        doc = self.browser.document()
        doc.clear()
        doc.setDocumentMargin(6)
        if not self._days:
            self.browser.setHtml(
                tr('<div style="color:{0}">（没有聊天记录）</div>').format(p.text_muted)
            )
            return

        # ★ 原版记录行是**深绿**（`_o_full_left.png` 逐像素采样 RGB(0,130,66)），
        #   不是强调色，也不是粗体 —— 一页就是一天的历史日志，整页一个色。
        head_fmt = QTextCharFormat()
        head_fmt.setForeground(QBrush(QColor(_HEAD_GREEN if not p.dark else p.primary_light)))
        time_fmt = QTextCharFormat()
        time_fmt.setForeground(QBrush(QColor(_HEAD_GREEN if not p.dark else p.primary_light)))
        date_fmt = QTextCharFormat()
        date_fmt.setForeground(QBrush(QColor(p.text_muted if p.dark else _HEAD_GREEN)))
        # 日期头**加粗**：它跟记录行同一个绿，不加粗会被当成"又一条消息"
        date_fmt.setFontWeight(QFont.DemiBold)
        body_fmt = QTextCharFormat()
        body_fmt.setForeground(QBrush(QColor(p.text)))
        file_fmt = QTextCharFormat()
        file_fmt.setForeground(QBrush(QColor("#1e88e5")))
        note_fmt = QTextCharFormat()
        note_fmt.setForeground(
            QBrush(QColor(p.primary_light if p.dark else _NOTICE_BLUE))
        )
        note_time_fmt = QTextCharFormat()
        note_time_fmt.setForeground(QBrush(QColor(p.text_muted)))

        head_block = QTextBlockFormat()
        head_block.setTopMargin(8)
        head_block.setBottomMargin(1)
        body_block = QTextBlockFormat()
        body_block.setTopMargin(1)
        body_block.setBottomMargin(1)
        date_block = QTextBlockFormat()
        date_block.setTopMargin(0)
        date_block.setBottomMargin(6)

        # ★ 记录区顶上写明**这一页是哪一天**（§2.78，用户要求）：
        #   原版一天一个 log 文件，"页"本身就是那天，所以它顶上第一行直接是
        #   `haha 21:41:26`、不写日期；我们存在一个库里、翻页时看不出是哪天，
        #   用户原话"历史聊天记录跨日了要显示日期"，所以每页补一行日期头。
        cursor = QTextCursor(doc)
        cursor.setBlockFormat(date_block)
        cursor.insertText(self._days[self._page - 1], date_fmt)
        for msg in self._messages_of_page():
            if msg.kind == MessageKind.SYSTEM:
                # §2.79：本地提示（已开始接收 / 接收完成 / 已删除…）。它没有
                # "发送者"，但**要带时间** —— 不然一屏提示分不清先后。
                # 接收完成那条的 text/note 是"文件名 + 保存路径"，这里拼回去。
                text = (
                    receive_done_text(msg.text, msg.note) if msg.note else msg.text
                )
                cursor.insertBlock(head_block)
                cursor.insertText(
                    time.strftime("%H:%M:%S", time.localtime(msg.timestamp)),
                    note_time_fmt,
                )
                cursor.insertText(f"  ⓘ {text}", note_fmt)
                continue

            cursor.insertBlock(head_block)
            who = tr("我") if msg.direction == Direction.OUT else (msg.peer_name or self._peer_label())
            cursor.insertText(f"{who} ", head_fmt)
            cursor.insertText(
                time.strftime("%H:%M:%S", time.localtime(msg.timestamp)), time_fmt
            )

            text = self._plain_text(msg)
            if text:
                cursor.insertBlock(body_block)
                cursor.insertText(text, body_fmt)

            # 附件：图片**同一行并排**（原版就是一张挨一张一排版），文件各自一行
            in_image_row = False
            for att in msg.attachments:
                if self._showable_image(att):
                    if in_image_row:
                        cursor.insertText("  ", body_fmt)
                    else:
                        cursor.insertBlock(body_block)
                        in_image_row = True
                    cursor.insertImage(self._image_format(att.local_path or ""))
                else:
                    in_image_row = False
                    cursor.insertBlock(body_block)
                    cursor.insertText(tr('[文件] {0}').format(att.name), file_fmt)

    def _showable_image(self, att) -> bool:
        """这张附件现在能不能真画出来（勾了"不显示图片内容"就不画）。"""
        if self.hide_images.isChecked() or not self._is_image(att):
            return False
        path = att.local_path or ""
        return bool(path) and os.path.isfile(path)

    def _peer_label(self) -> str:
        if self._row_ips:
            peer = self.app.peer(self._row_ips[0])
            if peer is not None:
                return peer.display_name
        return self._row_ips[0] if self._row_ips else ""

    @staticmethod
    def _is_image(att) -> bool:
        return os.path.splitext(att.name)[0] and att.name.lower().endswith(_IMAGE_EXTS)

    @staticmethod
    def _image_format(path: str) -> QTextImageFormat:
        fmt = QTextImageFormat()
        fmt.setName(path)
        image = QImage(path)
        if not image.isNull() and image.width() and image.height():
            scale = min(
                1.0,
                _IMAGE_MAX_W / image.width(),
                _IMAGE_MAX_H / image.height(),
            )
            fmt.setWidth(max(1, int(image.width() * scale)))
            fmt.setHeight(max(1, int(image.height() * scale)))
        return fmt

    @staticmethod
    def _plain_text(msg: Message) -> str:
        """正文：剔掉富文本标记和图片占位标记，只留人看得懂的字。"""
        text = msg.text or ""
        if msg.kind == MessageKind.IMAGE:
            _tid, text = split_marker(text)
        if "{/font;" in text:
            text = strip_markup(text)
        return text.strip()

    # ------------------------------------------------------------------
    # 分页
    # ------------------------------------------------------------------

    def page_first(self) -> None:
        self._goto(1)

    def page_prev(self) -> None:
        self._goto(self._page - 1)

    def page_next(self) -> None:
        self._goto(self._page + 1)

    def page_last(self) -> None:
        self._goto(len(self._days) or 1)

    def _goto(self, page: int) -> None:
        total = max(1, len(self._days))
        page = max(1, min(page, total))
        if page == self._page:
            return
        self._page = page
        self._render()
        self.browser.verticalScrollBar().setValue(0)

    def _on_spin_page(self, value: int) -> None:
        self._goto(value)

    # ------------------------------------------------------------------
    # 查找
    # ------------------------------------------------------------------

    def find_next(self) -> None:
        """在**当前选中用户**的记录里找关键词：跳到那一页并选中它。"""
        keyword = self.find_edit.text().strip()
        if not keyword:
            return
        if not self._all:
            QMessageBox.information(self, tr("查找"), tr("先在左边选一个用户。"))
            return

        for msg in self._all:
            haystack = " ".join(
                [self._plain_text(msg)] + [a.name for a in msg.attachments]
            )
            if keyword in haystack:
                day = time.strftime("%Y-%m-%d", time.localtime(msg.timestamp))
                if day in self._days:
                    self._page = self._days.index(day) + 1
                self._render()
                if not self.browser.find(keyword):
                    self.browser.moveCursor(QTextCursor.Start)
                    self.browser.find(keyword)
                return
        QMessageBox.information(self, tr("查找"), tr('没找到「{0}」。').format(keyword))

    # ------------------------------------------------------------------
    # 那一排按钮
    # ------------------------------------------------------------------

    def delete_log(self) -> None:
        """删除日志：删掉**左边选中的用户**的记录（原版就是删那个人的日志文件）。"""
        if not self._row_ips:
            QMessageBox.information(self, tr("删除日志"), tr("先在左边选一个用户。"))
            return
        label = self._peer_label()
        answer = QMessageBox.question(
            self,
            tr("删除日志"),
            tr('确实要删除与「{0}」的全部聊天记录吗？\n这一步不可撤销（不会动对方的记录）。').format(label),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        for ip in self._row_ips:
            self.history.clear_history(ip)
        self._row_ips = []
        self.reload()

    def repair_log(self) -> None:
        """修复日志文件：校验 + 压实数据库（原版修补的是 txt 日志）。"""
        status = self.history.maintain()
        QMessageBox.information(
            self, tr("修复日志文件"), tr('数据库校验：{0}\n已压实记录库。').format(status)
        )
        self.reload()

    def tidy_images(self) -> None:
        """整理图像文件：**把丢失的图片路径找回来**（按名换后缀 / 查传输表）。

        和原版"整理 Log 下散图"目的一致（让记录里的图能显示），但不动用户磁盘。
        """
        fixed = 0
        scanned = 0
        for msg in self._all:
            for att in msg.attachments:
                if not self._is_image(att):
                    continue
                scanned += 1
                if att.local_path and os.path.isfile(att.local_path):
                    continue
                before = att.local_path
                self.app.engine._backfill_image_path(msg)  # noqa: SLF001 - 复用同一套三级兜底
                if att.local_path and att.local_path != before:
                    self.history.add_message(msg)
                    fixed += 1
        self._render()
        QMessageBox.information(
            self,
            tr("整理图像文件"),
            tr('共检查 {0} 张图片，补回 {1} 个丢失的路径。').format(scanned, fixed)
            + ("" if scanned else tr("\n（当前用户没有图片记录）")),
        )

    def export(self) -> None:
        """导出：当前选中用户的全部记录（原版也是按用户导）。"""
        if not self._all:
            QMessageBox.information(self, tr("导出"), tr("当前没有可导出的记录。"))
            return
        label = self._peer_label() or tr("聊天记录")
        default = tr('聊天记录-{0}-{1}.txt').format(label, time.strftime('%Y%m%d-%H%M'))
        target, _ = QFileDialog.getSaveFileName(
            self, tr("导出聊天记录"), default, "文本文件 (*.txt)"
        )
        if not target:
            return
        try:
            text = export_messages_to_text(self._all, label)
            with open(target, "w", encoding="utf-8") as fh:
                fh.write(text)
        except OSError as exc:
            QMessageBox.warning(self, tr("导出失败"), str(exc))
            return
        QMessageBox.information(self, tr("导出完成"), tr('已保存到：\n{0}').format(target))

    def import_log(self) -> None:
        """导入：读一个本程序导出的 txt，把记录并到左边选中的用户名下。

        行格式与 :func:`export_messages_to_text` 一致：``[时间] 谁: 内容``。
        """
        if not self._row_ips:
            QMessageBox.information(self, tr("导入"), tr("先在左边选一个用户。"))
            return
        target, _ = QFileDialog.getOpenFileName(
            self, tr("导入聊天记录"), "", "文本文件 (*.txt);;所有文件 (*.*)"
        )
        if not target:
            return
        try:
            with open(target, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
        except OSError as exc:
            QMessageBox.warning(self, tr("导入失败"), str(exc))
            return

        peer_ip = self._row_ips[0]
        label = self._peer_label()
        added = 0
        for line in lines:
            parsed = _parse_log_line(line)
            if parsed is None:
                continue
            stamp, who, body = parsed
            self.history.add_message(
                Message(
                    peer_ip=peer_ip,
                    peer_name=label,
                    text=body,
                    direction=Direction.OUT if who == "我" else Direction.IN,
                    timestamp=stamp,
                )
            )
            added += 1
        self._load_user()
        QMessageBox.information(self, tr("导入完成"), tr('导入 {0} 条记录。').format(added))


def _parse_log_line(line: str) -> Optional[tuple[float, str, str]]:
    """``[2026-10-25 21:41:26] haha: 你好`` → ``(时间戳, haha, 你好)``。"""
    text = line.strip()
    if not text.startswith("[") or "]" not in text:
        return None
    head, rest = text[1:].split("]", 1)
    try:
        stamp = time.mktime(time.strptime(head.strip(), "%Y-%m-%d %H:%M:%S"))
    except (ValueError, OverflowError):
        return None
    rest = rest.strip()
    if ":" not in rest:
        return None
    who, body = rest.split(":", 1)
    if not who.strip():
        return None
    return stamp, who.strip(), body.strip()


__all__ = ["HistoryViewer"]
