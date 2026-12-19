"""设置对话框 —— 照原版飞秋的**左侧图标竖排导航 + 右侧页面**重做（§2.16）。

原版设置窗（虚机里逐页点开抄的）不是标签页，而是：

  * **左边一列 12 项**，每项一颗**蓝色渐变圆球 + 白色小图标**，右边跟中文名；
    选中项底色变白（和右侧页面连成一片）；列表本身没有滚动条、没有边框；
  * **右边一页**，页顶是标题条 —— **蓝字 + 蓝框 + 浅蓝渐变底**；
  * 页面底色是浅蓝灰，表单区是白底的分组框；
  * 底部居中两颗系统按钮「确定 / 取消」。

12 项的原文名称与顺序：

    个人资料设置 / 系统设置 / 发送接收设置 / 群设置 / 功能设置 / 网络设置
    显示设置 / 个性设置 / 网段好友IP设置 / 屏蔽垃圾信息设置 / 自定义信息设置
    插件管理及设置

复写版**保留这 12 项的编号与名称**，把现有配置项按主题分别归位。有几页
原版的能力复写版还没有（插件机制、屏蔽词），这些页面里会**明写"暂不支持"**
并放上同一主题下**已经能做**的事（例如"插件管理及设置"放数据维护），
而不是留一张空白页骗人。

与原版的差异：
  * 原版把配置写进注册表；复写版写 JSON 文件，因此多出导出/导入（在
    「自定义信息设置」页）。
  * 头像是固定画出来的橙色小人（原版可换位图头像）。
"""

from __future__ import annotations

import os
import sys
from typing import Optional

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QLinearGradient,
    QPainter,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFontComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from ..net.transfer import (
    LIMIT_RANGE,
    format_rate,
    limit_to_bytes_per_second,
)
from ..protocol.constants import ABSENCE_STATES, DEFAULT_PORT
from . import hotkey as _hotkey
from .widgets import make_number_spin
from . import icons
from .theme import SKINS, skin_labels
from ..i18n import TrTable, available_languages as _available_languages, tr
from ..i18n import tr

#: 导航栏宽度（原版实测约 150px，行高 42px）
NAV_WIDTH = 150
NAV_ROW_HEIGHT = 42

#: 路径行那两颗小按钮（「…」/「打开」）的局部样式。
#:
#: ★ 1.8.5：全局 QSS 给 ``QPushButton`` 的是 ``padding: 6px 14px`` ——
#: 左右 28px + 微软雅黑「打开」24px ⇒ sizeHint **54px**，而代码写死 44px，
#: 于是「开」被裁掉一半（用户截图）。压成 22px 高的紧凑按钮后 sizeHint
#: 只有 38px，既装得下也不把表单行撑高，更贴原版那颗小按钮。
PATH_PICK_QSS = "QPushButton { padding: 1px 6px; min-height: 18px; }"

#: 12 页：(key, 页面标题, 导航图标, 构建方法名)
#: 名称与顺序**照抄原版**，别改 —— 用户是对着原版一页页比的。
NAV_PAGES: list[tuple[str, str, str, str]] = TrTable([
    ("profile", tr("个人资料设置"), "person", "_page_profile"),
    ("system", tr("系统设置"), "settings", "_page_system"),
    ("sendrecv", tr("发送接收设置"), "transfer", "_page_send_recv"),
    ("group", tr("群设置"), "users", "_page_group"),
    ("feature", tr("功能设置"), "bulb", "_page_feature"),
    ("network", tr("网络设置"), "refresh", "_page_network"),
    ("display", tr("显示设置"), "image", "_page_display"),
    ("personal", tr("个性设置"), "face", "_page_personal"),
    ("subnet", tr("网段好友IP设置"), "search", "_page_subnet"),
    ("spam", tr("屏蔽垃圾信息设置"), "eraser", "_page_spam"),
    ("custom", tr("自定义信息设置"), "clip", "_page_custom"),
    ("plugin", tr("插件管理及设置"), "help", "_page_plugin"),
])


class _NavDelegate(QStyledItemDelegate):
    """左侧导航的画笔：蓝色渐变圆球 + 白色小图标 + 中文标签。

    原版那 12 颗球是**位图皮肤**（每颗图案都不一样）。复写版改成"一个通用
    圆球 + 现画的单色图标"—— 形状、色调、尺寸都对得上，但不用带 12 张位图，
    HiDPI 下也不会糊。选中项的底色刷成白色，和右边页面连成一片（原版如此）。
    """

    def __init__(self, parent=None, palette=None):
        super().__init__(parent)
        self.palette = palette

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        return QSize(NAV_WIDTH, NAV_ROW_HEIGHT)

    def paint(self, painter: QPainter, option, index) -> None:
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = option.rect
        selected = bool(option.state & QStyle.State_Selected)

        # Apple 格局：系统设置式侧栏 —— 没有渐变圆球；选中是一枚浅色胶囊 +
        # 强调色图标，未选中是次要灰图标 + 正文色文字。
        if getattr(self.palette, "is_apple", False):
            body = rect.adjusted(4, 3, -4, -3)
            if selected:
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(self.palette.primary_light))
                painter.drawRoundedRect(body, 7, 7)
            elif option.state & QStyle.State_MouseOver:
                hover = "#E5E5EA" if not self.palette.dark else "#3A3A3C"
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(hover))
                painter.drawRoundedRect(body, 7, 7)
            name = index.data(Qt.UserRole + 1) or "person"
            px = icons.pixmap(
                name,
                self.palette.primary if selected else self.palette.text_muted,
                15,
            )
            if not px.isNull():
                painter.drawPixmap(
                    body.left() + 9, body.top() + (body.height() - px.height()) // 2, px
                )
            font = QFont(option.font)
            font.setPointSizeF(10.0)
            font.setBold(selected)
            painter.setFont(font)
            painter.setPen(QColor(self.palette.text))
            text_rect = QRect(
                body.left() + 34, body.top(), body.width() - 36, body.height()
            )
            painter.drawText(
                text_rect, Qt.AlignVCenter | Qt.AlignLeft,
                index.data(Qt.DisplayRole) or "",
            )
            painter.restore()
            return

        # 底色：选中 = 白（和右侧页面连成一片），未选中 = 主色的浅色竖渐变。
        # 原版这里是浅蓝灰；换成"皮肤的浅色调"才不至于在别的皮肤下突兀。
        if selected:
            painter.fillRect(rect, QColor("#ffffff"))
        else:
            base = QColor(
                getattr(self.palette, "primary_light", "") or "#e8f0f6"
            )
            top = base.lighter(104)
            bottom = base.darker(108)
            grad = QLinearGradient(rect.topLeft(), rect.bottomLeft())
            grad.setColorAt(0.0, top)
            grad.setColorAt(1.0, bottom)
            painter.fillRect(rect, grad)

        # 蓝色渐变圆球
        cx = rect.left() + 23
        cy = rect.top() + rect.height() / 2
        ball = QRadialGradient(cx - 4, cy - 5, 17)
        ball.setColorAt(0.0, QColor("#b9dcf7"))
        ball.setColorAt(0.55, QColor("#5a9ad4"))
        ball.setColorAt(1.0, QColor("#2a6bb0"))
        painter.setPen(Qt.NoPen)
        painter.setBrush(ball)
        painter.drawEllipse(int(cx - 13), int(cy - 13), 26, 26)

        # 球里的白色小图标
        name = index.data(Qt.UserRole + 1) or "person"
        px = icons.pixmap(name, "#ffffff", 15, 1.0)
        if not px.isNull():
            painter.drawPixmap(int(cx - 7), int(cy - 7), px)

        # 文字
        font = QFont(option.font)
        font.setPointSizeF(9.0)
        font.setBold(selected)
        painter.setFont(font)
        painter.setPen(QColor("#0b2f57") if selected else QColor("#1d4266"))
        text_rect = QRect(rect.left() + 42, rect.top(), rect.width() - 46, rect.height())
        painter.drawText(text_rect, Qt.AlignVCenter | Qt.AlignLeft,
                         index.data(Qt.DisplayRole) or "")
        painter.restore()


class SettingsDialog(QDialog):
    """设置窗口。点"确定"才写盘，中途取消不留痕。"""

    def __init__(self, app, *, palette, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.app = app
        self.palette = palette
        self._pending: dict = {}

        self.setObjectName("settingsDialog")
        self.setWindowTitle(tr("设置"))
        self.resize(760, 620)
        self.setMinimumSize(660, 520)

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(8)

        body = QHBoxLayout()
        body.setSpacing(8)

        # ---- 左：12 项图标竖排导航 ----
        self.nav = QListWidget()
        self.nav.setObjectName("settingsNav")
        self.nav.setItemDelegate(_NavDelegate(self.nav, palette))
        self.nav.setFixedWidth(NAV_WIDTH)
        self.nav.setFrameShape(QFrame.NoFrame)
        self.nav.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.nav.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.nav.setSelectionMode(QAbstractItemView.SingleSelection)
        self.nav.setUniformItemSizes(True)
        self.nav.setFocusPolicy(Qt.NoFocus)
        for _key, title, icon_name, _builder in NAV_PAGES:
            item = QListWidgetItem(title)
            item.setData(Qt.UserRole + 1, icon_name)
            item.setSizeHint(QSize(NAV_WIDTH, NAV_ROW_HEIGHT))
            self.nav.addItem(item)
        body.addWidget(self.nav)

        # ---- 右：页面标题条 + 页面堆栈 ----
        right = QWidget()
        right.setObjectName("settingsPage")
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(8, 8, 8, 8)
        right_layout.setSpacing(8)

        self.page_title = QLabel()
        self.page_title.setObjectName("settingsPageTitle")
        right_layout.addWidget(self.page_title)

        self.stack = QStackedWidget()
        for _key, _title, _icon, builder in NAV_PAGES:
            self.stack.addWidget(getattr(self, builder)())
        right_layout.addWidget(self.stack, 1)

        body.addWidget(right, 1)
        root.addLayout(body, 1)

        # ---- 底部：确定 / 取消（原版是居中的两颗系统按钮）----
        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton(tr("取消"))
        cancel.setObjectName("settingsAction")
        cancel.setMinimumWidth(96)
        cancel.clicked.connect(self.reject)
        row.addWidget(cancel)
        ok = QPushButton(tr("确定"))
        ok.setObjectName("settingsAction")
        ok.setMinimumWidth(96)
        ok.setDefault(True)
        ok.clicked.connect(self._apply)
        row.addWidget(ok)
        row.addStretch(1)
        root.addLayout(row)

        self.nav.currentRowChanged.connect(self._on_nav_changed)
        self.nav.setCurrentRow(0)
        self._load_from_settings()

    def _on_nav_changed(self, row: int) -> None:
        if row < 0:
            return
        self.stack.setCurrentIndex(row)
        self.page_title.setText(NAV_PAGES[row][1])

    # ==================================================================
    # 12 个页面
    # ==================================================================

    def _form_page(self) -> tuple[QWidget, QFormLayout]:
        page = QWidget()
        page.setObjectName("settingsForm")
        form = QFormLayout(page)
        form.setSpacing(6)
        form.setContentsMargins(10, 10, 10, 10)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        return page, form

    # ---- 1. 个人资料设置 ----

    def _page_profile(self) -> QWidget:
        page, form = self._form_page()

        self.user_name = QLineEdit()
        # ★ 1.8.24（§2.113）：留空 = 用系统登录名。把那个名字直接摆在占位提示里，
        #   用户清空之前就能看到"会变成什么"，不用猜。
        self.user_name.setPlaceholderText(
            tr('留空则使用系统登录名：{0}').format(self.app.settings.login_name)
        )
        form.addRow(tr("用户名："), self.user_name)
        form.addRow("", _hint(tr("局域网里其他人看到的名字。留空会用系统登录名。")))

        self.group_name = QLineEdit()
        form.addRow(tr("组名："), self.group_name)
        form.addRow("", _hint(tr("上线广播里带的分组名，对方的列表按它分组。")))

        self.signature = QLineEdit()
        form.addRow(tr("个性签名："), self.signature)
        form.addRow("", _hint(tr("显示在对方好友列表的第二行。")))

        self.absence = QComboBox()
        for code, label in ABSENCE_STATES.items():
            self.absence.addItem(label, code)
        form.addRow(tr("当前状态："), self.absence)
        form.addRow("", _hint(tr("状态一改就立刻广播出去。")))

        form.addRow("", _hint(
            tr("原版这一页还有「头像 / 个人形象照片 / 以下个人信息共享」（办公电话、"
            "手机、邮箱、地址、其他）。复写版目前**不发送**这类附加资料，"
            "头像也固定为画出来的橙色小人，所以这里没有对应控件。")
        ))
        return _scrollable(page)

    # ---- 2. 系统设置 ----

    def _page_system(self) -> QWidget:
        """「系统设置」页 —— 照原版截图逐项复刻（§2.33）。

        能接真功能的都接了：开机自启/启动最小化/托盘左键/关闭到托盘/
        置顶/保存聊天记录开关/三组全局热键；纯展示项（工作目录、配置
        保存位置、JSON 路径）显示的是**真实路径**；图标自定义与内存监测、
        版本检查暂不生效（自绘图标体系 + 纯局域网），存配置并给提示。
        """
        page, form = self._form_page()

        # ---- 第一行：开机自动运行 + 托盘左键（截图同一行两项）----
        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        self.auto_start = QCheckBox(tr("开机自动运行此程序"))
        self.tray_left_click_show = QCheckBox(tr("左键单击托盘图标打开主界面"))
        row_layout.addWidget(self.auto_start)
        row_layout.addWidget(self.tray_left_click_show)
        row_layout.addStretch(1)
        form.addRow("", row)

        # ★ 1.9.77（§2.232）：**界面语言**。中文是默认，且中文模式与改造前
        #   逐字一致（原版没有英文）；英文是附加语言，未翻译的句子回退中文。
        self._language_changed = False
        self.language = QComboBox()
        for code, label in _available_languages():
            self.language.addItem(label, code)
        form.addRow(tr("界面语言："), self.language)
        form.addRow("", _hint(tr("英文为附加语言，未翻译的文案会显示中文。切换后立即生效。")))

        self.start_minimized = QCheckBox(tr("开机自动运行时，程序自动最小化"))
        form.addRow("", self.start_minimized)

        self.run_minimized = QCheckBox(tr("双击运行程序时，程序自动最小化"))
        form.addRow("", self.run_minimized)

        self.close_to_tray = QCheckBox(tr("关闭主面板时，不退出程序,最小化到任务栏"))
        form.addRow("", self.close_to_tray)

        self.minimize_on_idle = QCheckBox(tr("程序运行过程中，占用内存自动最小化"))
        form.addRow("", self.minimize_on_idle)
        form.addRow("", _hint(tr("复写版暂不做内存监测，勾选仅保存。")))

        self.auto_check_update = QCheckBox(tr("自动检查最新版本"))
        form.addRow("", self.auto_check_update)
        form.addRow("", _hint(tr("复写版纯局域网运行，暂不联网检查更新，勾选仅保存。")))

        self.auto_hide_dock = QCheckBox(tr("主面板自动停靠隐藏"))
        form.addRow("", self.auto_hide_dock)

        self.no_dock_bottom = QCheckBox(tr("主面板不自动停靠在下方"))
        form.addRow("", self.no_dock_bottom)

        self.always_on_top = QCheckBox(tr("主面板始终保持在其它窗口前端"))
        form.addRow("", self.always_on_top)

        # ---- 保存聊天记录 + 路径（真实 db 路径，只读）----
        self.save_history = QCheckBox(tr("保存聊天记录"))
        self.history_path = QLineEdit()
        self.history_path.setReadOnly(True)
        from ..store.config import data_dir  # 局部导入避免循环

        self.history_path.setText(os.path.join(data_dir(), "linx.db"))
        history_pick = QPushButton("…")
        history_pick.setStyleSheet(PATH_PICK_QSS)
        history_pick.setFixedWidth(max(28, history_pick.sizeHint().width()))
        history_pick.clicked.connect(
            lambda: _open_in_file_manager(os.path.dirname(self.history_path.text()))
        )
        history_pick.setToolTip(tr("打开聊天记录所在文件夹"))
        history_row = QWidget()
        hr = QHBoxLayout(history_row)
        hr.setContentsMargins(0, 0, 0, 0)
        hr.addWidget(self.history_path, 1)
        hr.addWidget(history_pick)
        form.addRow(self.save_history, history_row)

        # ---- 系统工作目录（真实路径 + 打开）----
        self.work_dir = QLineEdit(str(data_dir()))
        self.work_dir.setReadOnly(True)
        open_dir = QPushButton(tr("打开"))
        open_dir.setStyleSheet(PATH_PICK_QSS)
        # 宽度按**实际字宽**算（§2.61：判字号/裁字要量字宽，别照抄原版像素）。
        open_dir.setFixedWidth(max(44, open_dir.sizeHint().width()))
        open_dir.clicked.connect(
            lambda: _open_in_file_manager(self.work_dir.text())
        )
        work_row = QWidget()
        wr = QHBoxLayout(work_row)
        wr.setContentsMargins(0, 0, 0, 0)
        wr.addWidget(self.work_dir, 1)
        wr.addWidget(open_dir)
        form.addRow(tr("设置系统工作目录："), work_row)

        # ---- 配置保存位置（注册表 / JSON 文件，复写版恒用文件）----
        cfg_row = QWidget()
        cr = QHBoxLayout(cfg_row)
        cr.setContentsMargins(0, 0, 0, 0)
        self.cfg_registry = QRadioButton(tr("注册表"))
        self.cfg_xml = QRadioButton(tr("JSON 配置文件"))
        cr.addWidget(self.cfg_registry)
        cr.addWidget(self.cfg_xml)
        cr.addStretch(1)
        form.addRow(tr("配置设置信息保存位置："), cfg_row)
        form.addRow("", _hint(tr("复写版统一用 JSON 配置文件保存，此处选择仅作记录。")))

        self.cfg_xml_path = QLineEdit(self._settings_json_path())
        self.cfg_xml_path.setReadOnly(True)
        form.addRow(tr("JSON 配置文件保存路径："), self.cfg_xml_path)

        # ---- 热键（截图 4 框；截图热键框与个性设置页共用同一字段）----
        self.hotkey_show_window = QLineEdit()
        self.hotkey_show_window.setToolTip(
            tr("全局热键，如 Ctrl+Alt+X；清空 = 不启用。保存后立即生效。")
        )
        form.addRow(tr("提取消息、打开窗口热键："), self.hotkey_show_window)

        self.hotkey_boss_key = QLineEdit()
        self.hotkey_boss_key.setToolTip(
            tr("老板键：一键隐藏/显示本程序所有窗口。如 Ctrl+Alt+B；清空 = 不启用。")
        )
        form.addRow(tr("老板键(隐藏显示所有窗口)："), self.hotkey_boss_key)

        self.hotkey_recent = QLineEdit()
        self.hotkey_recent.setToolTip(tr("按下切换到「最近联系人」列表；清空 = 不启用。"))
        form.addRow(tr("最近联系人热键："), self.hotkey_recent)

        self.system_screenshot_hotkey = QLineEdit()
        self.system_screenshot_hotkey.setReadOnly(True)
        self.system_screenshot_hotkey.setToolTip(
            tr("与「个性设置」页的截图热键是同一项，请到那一页修改。")
        )
        form.addRow(tr("截图热键："), self.system_screenshot_hotkey)

        # 非 Windows 没有 RegisterHotKey（§2.45）：这几框留着（配置还能看，
        # 换平台时不用重填），但**禁用**并说明原因 —— 否则用户改完保存、
        # 按了没反应，只会以为是软件的锅。
        if not _hotkey.supported():
            hint = tr("全局热键仅 Windows 支持，当前平台不生效（配置会保留）。")
            for _box in (
                self.hotkey_show_window,
                self.hotkey_boss_key,
                self.hotkey_recent,
                self.system_screenshot_hotkey,
            ):
                _box.setEnabled(False)
                _box.setToolTip(hint)

        # ---- 自定义图标（自绘体系暂不生效，存配置）----
        self.icon_online = QLineEdit()
        self.icon_offline = QLineEdit()
        self.icon_hide = QLineEdit()
        self.icon_msg = QLineEdit()
        for line, label in (
            (self.icon_online, tr("在线图标")),
            (self.icon_offline, tr("离线图标")),
            (self.icon_hide, tr("隐身图标")),
            (self.icon_msg, tr("消息图标")),
        ):
            line.setPlaceholderText(tr("（自绘图标，暂不支持自定义位图）"))
            form.addRow(label, line)

        return _scrollable(page)

    def _settings_json_path(self) -> str:
        """配置文件的真实落盘路径（统一 JSON，"JSON 配置文件"展示项）。"""
        try:
            return str(self.app.settings_manager.path)
        except Exception:  # noqa: BLE001 - 路径拿不到就别让设置窗炸了
            return ""

    # ---- 3. 发送接收设置 ----

    def _page_send_recv(self) -> QWidget:
        page, form = self._form_page()

        # ★ 1.5.12：文案照用户要求改 —— 默认「Enter 只换行」，发送走按钮或 Alt+S。
        #   第二项是原版行为，留给习惯回车就发的人自己打开。
        self.send_with_enter = QComboBox()
        self.send_with_enter.addItem(tr("Enter 只换行，「发送」按钮或 Alt+S 发送"), False)
        self.send_with_enter.addItem(tr("Enter 直接发送，Shift+Enter 换行"), True)
        form.addRow(tr("发送快捷键："), self.send_with_enter)

        self.close_after_send = QCheckBox(tr("发送后关闭聊天窗口"))
        form.addRow("", self.close_after_send)

        self.clear_input_after_close = QCheckBox(tr("关闭后清空输入框内容"))
        form.addRow("", self.clear_input_after_close)

        self.release_after_close = QCheckBox(tr("关闭时释放聊天窗口资源（省内存）"))
        form.addRow("", self.release_after_close)

        self.notify_on_open = QCheckBox(tr("对方打开消息时通知我（已读回执）"))
        form.addRow("", self.notify_on_open)
        form.addRow("", _hint(tr("置 READCHECKOPT，对方读完回一条回执。部分老客户端不支持。")))

        self.download_dir = QLineEdit()
        pick = QPushButton(tr("浏览…"))
        pick.clicked.connect(self._pick_download_dir)
        pick_row = QWidget()
        pick_layout = QHBoxLayout(pick_row)
        pick_layout.setContentsMargins(0, 0, 0, 0)
        pick_layout.addWidget(self.download_dir, 1)
        pick_layout.addWidget(pick)
        form.addRow(tr("接收目录："), pick_row)

        # ★ 1.9.6（§2.146）：目录**存在**不等于**能写**。重装系统后这里常指着
        #   上一个用户的桌面 —— 目录还在，但 ACL 不让写，于是收图/收文件全部
        #   失败，界面上只有一句"拒绝访问"。开窗和选目录时各探一次，当场红字
        #   说明（不弹窗，用户明确不喜欢弹窗）。
        self.download_hint = _hint("")
        form.addRow("", self.download_hint)

        self.open_folder_after_receive = QCheckBox(tr("接收完成后打开所在文件夹"))
        form.addRow("", self.open_folder_after_receive)

        self.auto_accept_files = QCheckBox(tr("自动接收所有文件（不弹确认框）"))
        form.addRow("", self.auto_accept_files)
        form.addRow("", _hint(tr("⚠ 开启后任何人都能往你机器上写文件，仅在完全可信的内网使用。")))

        self.max_concurrent = QSpinBox()
        self.max_concurrent.setRange(1, 16)
        form.addRow(tr("最大并发传输数："), self.max_concurrent)

        # ---- 断点续传阈值（官网:"默认文件大于 1M 时才开启，也可自定义设置"）----
        self.resume_threshold = QSpinBox()
        self.resume_threshold.setRange(0, 1024 * 1024)
        self.resume_threshold.setSingleStep(256)
        self.resume_threshold.setSuffix(" KB")
        self.resume_threshold.setSpecialValueText("不限大小")
        form.addRow(tr("断点续传阈值："), self.resume_threshold)
        form.addRow("", _hint(
            tr("超过该大小的文件才启用断点续传（原版默认 1 M）。"
            "取消或传输中断时保留断点文件，下次收到同一文件从中断处接着传。"
            "选「不限大小」表示所有文件都可续传。")
        ))

        # ---- 发送限速（原版「文件传送监视」窗里的「限速值 / 应用限速值」）----
        # §2.49：点进去全选（不然敲的数字只是插进旧值里）、滚轮不误改。
        self.send_speed_limit = make_number_spin(
            minimum=0,
            maximum=LIMIT_RANGE,
            step=100,
            zero_text=tr("不限制"),
            tooltip=tr("0-10000，0 不限制，值越大速度越小"),
            width=140,
        )
        self.send_speed_limit.valueChanged.connect(self._update_limit_hint)
        form.addRow(tr("发送文件网速限制："), self.send_speed_limit)
        # 这个 0-10000 是**延迟参数**，不是字节速率；不折算成人话没人知道自己
        # 限成了多少（填 2230 其实是 ~1.1 MB/s，用户会以为"1 就够快了"）。
        self.limit_hint = _hint("")
        form.addRow("", self.limit_hint)
        form.addRow("", _hint(
            tr("0-10000，0 不限制，值越大速度越小（跟着原版走 —— 它不是字节速率，"
            "而是一个延迟参数）。平时也可以直接在主菜单「文件传送监视」里改。")
        ))
        self._update_limit_hint()

        return _scrollable(page)

    def _update_limit_hint(self, *_ignored) -> None:
        """把"值越大越慢"的延迟参数折算成等效速率（§2.49）。

        这个框里填的是**延迟参数**，不是字节速率：填 2230 其实是 ~1.1 MB/s，
        用户按"1 = 1MB/s"的直觉填只会得到完全不同的结果。所以旁边必须有一行
        实时显示"现在到底限成了多少"。
        """
        label = getattr(self, "limit_hint", None)
        if label is None:
            return
        value = int(self.send_speed_limit.value())
        label.setText(
            tr('当前等效速率约 {0}').format(format_rate(limit_to_bytes_per_second(value)))
            if value
            else tr("当前不限速（全速发送）")
        )

    # ---- 4. 群设置 ----

    def _page_group(self) -> QWidget:
        page, form = self._form_page()

        self.dedupe_by_host = QCheckBox(tr("同一台机器只显示一条（推荐）"))
        form.addRow("", self.dedupe_by_host)
        form.addRow("", _hint(tr("多网卡机器会对每个网卡广播一次，原版会因此重复显示同一个用户。")))

        self.enable_multicast = QCheckBox(tr("同时使用组播发现（224.0.0.1）"))
        form.addRow("", self.enable_multicast)
        form.addRow("", _hint(tr("有些交换机会拦广播但不拦组播；两个都开兼容性最好。")))

        self.auto_group = QCheckBox(tr("我的好友组下成员自动分组"))
        form.addRow("", self.auto_group)
        form.addRow("", _hint(
            tr("对应原版右键菜单里那一项。开着按对端**自己声明的组名**建子分组"
            "（树就是「我的好友 → 组名 → 好友」三级）；关掉则全部平铺在「我的好友」下。\n"
            "「把好友移动到组 / 修改组名」只改本地视图，不会动对端声明的组名。")
        ))

        form.addRow("", _hint(
            tr("原版「群设置」管的是**群组广播**（一次发给分组里的所有人）——"
            "原版图标栏第 2 颗「创建或搜索群」和所谓的「与多人对话」窗就是它，"
            "复写版还没实现（见 README §十 的待办）。\n"
            "复写版目前的群发是**多选好友后直接发**，没有常驻的分组名单，"
            "所以这一页只有上面几个与「谁能出现在列表里、怎么分组」有关的开关。")
        ))
        return _scrollable(page)

    # ---- 5. 功能设置 ----

    def _page_feature(self) -> QWidget:
        page, form = self._form_page()

        # 「保存聊天记录」挪到系统设置页（原版就在那儿），这里不再重复。

        self.show_images_in_history = QCheckBox(tr("聊天记录中显示图片"))
        form.addRow("", self.show_images_in_history)

        self.show_input_state = QCheckBox(tr("显示对方「正在输入」"))
        form.addRow("", self.show_input_state)

        self.sound_enabled = QCheckBox(tr("新消息提示音"))
        form.addRow("", self.sound_enabled)

        self.do_not_disturb = QCheckBox(tr("勿扰模式（不弹消息框）"))
        form.addRow("", self.do_not_disturb)
        form.addRow("", _hint(
            tr("开启后收到消息不再自动弹出聊天窗、不弹提示框、不响提示音，"
            "只在好友列表上打未读角标 —— 消息照收照存，点开就能看到。")
        ))

        self.knock_enabled = QCheckBox(tr("允许窗口抖动"))
        form.addRow("", self.knock_enabled)

        # ---- 截图（教程"一、开始截图"方式二 + 原版字符串 18696/18698/18700）----
        self.screenshot_hotkey = QLineEdit()
        self.screenshot_hotkey.setPlaceholderText(tr("如 Ctrl+Alt+A；留空 = 不启用"))
        self.screenshot_hotkey.setToolTip(
            tr("截图热键：设置后全局生效（程序在托盘时也能按）。"
            "格式：修饰键 + 主键，如 Ctrl+Alt+A、F9")
        )
        form.addRow(tr("截图热键："), self.screenshot_hotkey)
        form.addRow("", _hint(
            tr("教程方式二：「设置好截图热键后，以后只要按设置的热键即可开始截图」。")
        ))
        if not _hotkey.supported():
            self.screenshot_hotkey.setEnabled(False)
            self.screenshot_hotkey.setToolTip(
                tr("截图热键仅 Windows 支持，当前平台不生效（配置会保留）。")
            )

        self.screenshot_hide_window = QCheckBox(tr("截图时隐藏当前窗口"))
        form.addRow("", self.screenshot_hide_window)

        self.screenshot_hide_delay_ms = QSpinBox()
        self.screenshot_hide_delay_ms.setRange(0, 3000)
        self.screenshot_hide_delay_ms.setSuffix(tr(" 毫秒"))
        form.addRow(tr("隐藏窗口等待时间："), self.screenshot_hide_delay_ms)
        form.addRow("", _hint(
            tr("教程注：「会有一个等待当前窗口隐藏的时间，这个时间是可以自定义的」。")
        ))

        return _scrollable(page)

    # ---- 6. 网络设置 ----

    def _page_network(self) -> QWidget:
        page, form = self._form_page()

        # ★ 1.9.63（§2.217）：原版「网络设置 → 多网卡电脑请指定 → 指定 IP 地址」。
        #   钉住之后**只从这块网卡收发**（广播 / 组播 / 组播套接字全跟着走），
        #   界面显示的"我的 IP"也用它。空 = 自动（真实内网段优先）。
        self.bind_ip = QComboBox()
        self.bind_ip.addItem(tr("自动（推荐）"), "")
        try:
            from ..net.transport import list_interfaces

            for iface in list_interfaces():
                label = f"{iface.ip}（{iface.name}）"
                self.bind_ip.addItem(label, iface.ip)
        except Exception:                                  # noqa: BLE001
            pass
        form.addRow(tr("指定网卡地址："), self.bind_ip)
        form.addRow("", _hint(
            tr("多网卡机器（Hyper-V / WSL / 虚拟网卡多）时用它钉住一块，"
            "避免界面显示 APIPA（169.254.x）或消息从错误的网卡发出。"
            "**改完下次运行才生效**（与原版一致）。")
        ))

        self.port = QSpinBox()
        self.port.setRange(1, 65535)
        form.addRow(tr("监听端口："), self.port)
        form.addRow("", _hint(tr('标准端口是 {0}。改端口后与用默认端口的客户端无法互相发现。').format(DEFAULT_PORT)))

        self.refresh_interval = QSpinBox()
        self.refresh_interval.setRange(0, 600)
        self.refresh_interval.setSuffix(tr(" 秒（0 = 关闭）"))
        form.addRow(tr("定时重新广播："), self.refresh_interval)
        form.addRow("", _hint(tr("默认关闭。开启后会周期性向局域网重发上线广播，对同网段其他人略有打扰。")))

        self.offline_timeout = QSpinBox()
        self.offline_timeout.setRange(30, 3600)
        self.offline_timeout.setSuffix(tr(" 秒"))
        form.addRow(tr("离线判定超时："), self.offline_timeout)
        form.addRow("", _hint(tr("对方崩溃或断网时不会发下线广播，只能靠超时清理。原版经常残留「幽灵好友」。")))

        self.ipmsg_compatible = QCheckBox(tr("兼容飞鸽传书（IPMsg）协议"))
        form.addRow("", self.ipmsg_compatible)

        self.legacy_encoding = QCheckBox(tr("与老版本通信时使用 GBK 编码"))
        form.addRow("", self.legacy_encoding)
        form.addRow("", _hint(
            tr("**默认必须开着**：原版（Delphi 版）用 A 版 Win32 API 拼报文，全程 GBK。"
            "关掉它会按 UTF-8 发，对方列表里就是乱码。")
        ))

        self.show_peer_version = QCheckBox(tr("在列表中显示对方版本号"))
        form.addRow("", self.show_peer_version)

        return _scrollable(page)

    # ---- 7. 显示设置 ----

    def _page_display(self) -> QWidget:
        page, form = self._form_page()

        self.skin = QComboBox()
        for key, label in skin_labels():
            self.skin.addItem(f"● {label}", key)
            self.skin.setItemData(
                self.skin.count() - 1, QColor(SKINS[key].primary), Qt.DecorationRole
            )
        form.addRow(tr("皮肤："), self.skin)
        form.addRow("", _hint(tr("原版是位图皮肤；复写版用配色方案实时生成，切换立即生效。")))

        self.font_family = QFontComboBox()
        form.addRow(tr("界面字体："), self.font_family)

        self.font_size = QSpinBox()
        self.font_size.setRange(8, 20)
        form.addRow(tr("界面字号："), self.font_size)

        self.icon_size = QComboBox()
        for key, label in (("large", "大图标"), ("small", "小图标"), ("tree", "树形紧凑")):
            self.icon_size.addItem(label, key)
        form.addRow(tr("列表图标大小："), self.icon_size)

        self.opacity = QSpinBox()
        self.opacity.setRange(40, 100)
        self.opacity.setSuffix(" %")
        form.addRow(tr("窗口不透明度："), self.opacity)

        return _scrollable(page)

    # ---- 8. 个性设置 ----

    def _page_personal(self) -> QWidget:
        page, form = self._form_page()

        self.compact_profile = QCheckBox(tr("显示清爽资料（隐藏签名等次要信息）"))
        form.addRow("", self.compact_profile)

        form.addRow("", _hint(
            tr("原版「个性设置」可以换头像、换气泡、调节消息区的文字颜色和行距。"
            "复写版这一页目前只有「清爽资料」这一项 —— 其余选项还没做，"
            "所以不摆空控件。")
        ))
        return _scrollable(page)

    # ---- 9. 网段好友IP设置 ----

    def _page_subnet(self) -> QWidget:
        """网段好友IP设置（1.10.15 补全，照原版页面的各项）。

        - 从/到 → 「添加>>」追加一个 IP 范围到列表（单个 IP 也行）
        - 列表可「移除<<」「清空」「导出…」「导入…」
        - 「刷新时，分批次增加其它网段好友」+ 每批 IP 数 / 间隔秒数
        - 「刷新时从下面指定的IP列表中获取好友」+ 独立 IP 列表（可写 ip:port）
        """
        page, form = self._form_page()

        # ---- IP 范围输入行 ----
        range_row = QHBoxLayout()
        range_row.setContentsMargins(0, 0, 0, 0)
        range_row.setSpacing(6)
        self.subnet_from = QLineEdit("0.0.0.0")
        self.subnet_to = QLineEdit("0.0.0.0")
        for edit in (self.subnet_from, self.subnet_to):
            edit.setFixedWidth(120)
            edit.setMaxLength(15)
            edit.setAlignment(Qt.AlignCenter)
        range_row.addWidget(QLabel(tr("从")))
        range_row.addWidget(self.subnet_from)
        range_row.addSpacing(8)
        range_row.addWidget(QLabel(tr("到")))
        range_row.addWidget(self.subnet_to)
        range_row.addStretch(1)
        form.addRow(tr("其他网段 IP 范围："), range_row)

        # ---- 范围列表 + 操作按钮 ----
        self.extra_subnets = QListWidget()
        self.extra_subnets.setObjectName("settingsList")
        self.extra_subnets.setMaximumHeight(130)
        form.addRow(
            tr("其他网段好友："),
            _with_buttons(
                self.extra_subnets,
                (tr("添加>>"), self._add_subnet_range),
                (tr("移除<<"), self._remove_subnet_range),
                (tr("清空"), self._clear_subnets),
                (tr("导出…"), self._export_subnets),
                (tr("导入…"), self._import_subnets),
            ),
        )

        # ---- 分批刷新 ----
        self.subnet_batch_enabled = QCheckBox(tr("刷新时，分批次增加其它网段好友"))
        self.subnet_batch_enabled.toggled.connect(self._sync_subnet_enabled)
        form.addRow("", self.subnet_batch_enabled)

        batch_row = QHBoxLayout()
        batch_row.setContentsMargins(0, 0, 0, 0)
        batch_row.setSpacing(6)
        self.subnet_batch_size = QSpinBox()
        self.subnet_batch_size.setRange(1, 65535)
        self.subnet_batch_size.setValue(255)
        self.subnet_batch_size.setFixedWidth(84)
        self.subnet_batch_interval = QDoubleSpinBox()
        self.subnet_batch_interval.setRange(0.1, 3600.0)
        self.subnet_batch_interval.setDecimals(1)
        self.subnet_batch_interval.setSingleStep(0.5)
        self.subnet_batch_interval.setValue(3.0)
        self.subnet_batch_interval.setSuffix(tr(" 秒"))
        self.subnet_batch_interval.setFixedWidth(90)
        batch_row.addWidget(QLabel(tr("每次发送的IP数")))
        batch_row.addWidget(self.subnet_batch_size)
        batch_row.addSpacing(14)
        batch_row.addWidget(QLabel(tr("每次发送间隔时间")))
        batch_row.addWidget(self.subnet_batch_interval)
        batch_row.addStretch(1)
        form.addRow("", batch_row)

        # ---- 指定 IP 列表 ----
        self.subnet_ip_list_enabled = QCheckBox(tr("刷新时从下面指定的IP列表中获取好友"))
        self.subnet_ip_list_enabled.toggled.connect(self._sync_subnet_enabled)
        form.addRow("", self.subnet_ip_list_enabled)

        self.subnet_ip_list = QListWidget()
        self.subnet_ip_list.setObjectName("settingsList")
        self.subnet_ip_list.setMaximumHeight(110)
        form.addRow(
            tr("指定 IP 列表："),
            _with_buttons(
                self.subnet_ip_list,
                (tr("添加…"), self._add_subnet_ip),
                (tr("删除选中"), self._remove_subnet_ip),
            ),
        )

        # 错误提示：红字贴在页底（不用弹窗，符合用户偏好）
        self.subnet_error = QLabel("")
        self.subnet_error.setStyleSheet("color: #c0392b;")
        self.subnet_error.setWordWrap(True)
        form.addRow("", self.subnet_error)

        form.addRow("", _hint(
            tr("跨网段时 UDP 广播过不了路由器：把对方的 IP 或整段（192.168.2.1-192.168.2.254）"
               "填在这里，复写版刷新好友时会直接单播上线报文去问。"
               "范围很大时请勾选分批，避免一次把几百上千个包同时甩出去。"
               "指定 IP 列表里的条目可以写 ip:端口。")
        ))

        self._sync_subnet_enabled()
        return _scrollable(page)

    # ---- 10. 屏蔽垃圾信息设置 ----

    def _page_spam(self) -> QWidget:
        page, form = self._form_page()



        self.use_auto_reply = QCheckBox(tr("启用自动回复"))
        form.addRow("", self.use_auto_reply)

        self.auto_reply_text = QLineEdit()
        form.addRow(tr("回复内容："), self.auto_reply_text)
        form.addRow("", _hint(
            tr("收到消息时自动回这一条。带自动回复标记的报文不会再触发回复，"
            "避免两台机器互相刷屏。")
        ))

        form.addRow("", _hint(
            tr("原版这一页还有「IP 黑名单 / 关键词过滤」。复写版**没有**做名单过滤 ——"
            "填进来的 IP 仍会出现在列表里，只是不弹提示。")
        ))
        return _scrollable(page)

    # ---- 11. 自定义信息设置 ----

    def _page_custom(self) -> QWidget:
        page = QWidget()
        page.setObjectName("settingsForm")
        root = QVBoxLayout(page)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        root.addWidget(_hint(
            tr("原版这一页编辑的是「随上线广播一起发出去的自定义字段」。"
            "复写版**不发送**自定义字段（多发的段会被原版的解析器丢掉），"
            "所以这一页改放**设置文件的导出 / 导入** —— 换机器时靠它搬家。")
        ))

        row1 = QHBoxLayout()
        export_cfg = QPushButton(tr("导出设置…"))
        export_cfg.clicked.connect(self._export_settings)
        row1.addWidget(export_cfg)
        import_cfg = QPushButton(tr("导入设置…"))
        import_cfg.clicked.connect(self._import_settings)
        row1.addWidget(import_cfg)
        row1.addStretch(1)
        root.addLayout(row1)

        self.data_dir_label = QLabel()
        self.data_dir_label.setWordWrap(True)
        self.data_dir_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.data_dir_label.setStyleSheet("color:#4a6b8a;font-size:8pt;")
        root.addWidget(self.data_dir_label)
        self._refresh_data_dir_label()

        root.addStretch(1)
        return _scrollable(page)

    # ---- 12. 插件管理及设置 ----

    def _page_plugin(self) -> QWidget:
        page = QWidget()
        page.setObjectName("settingsForm")
        root = QVBoxLayout(page)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        root.addWidget(_hint(
            tr("复写版是一个单体程序，**没有插件机制**，所以这一页不放插件列表。"
            "作为等价物，这里放原版「插件管理」旁边那类**数据维护**动作。")
        ))

        stats = self.app.stats()
        info = QLabel(
            tr('联系人 {0} 个 · 消息 {1} 条 · 传输记录 {2} 条').format(stats.get('peers', 0), stats.get('messages', 0), stats.get('transfers', 0))
        )
        info.setWordWrap(True)
        info.setStyleSheet("color:#1d4266;font-weight:600;")
        root.addWidget(info)

        root.addWidget(_hint(
            tr("原版把数据放在程序目录（linx\\db\\winfo.db），换目录就丢；"
            "复写版默认也放在工作目录（可执行文件所在的目录），"
            "整个文件夹拷到别的机器上就能接着用；只有该目录写不进去时"
            "（例如装在 Program Files）才回落到系统应用数据目录。")
        ))

        for text, slot in (
            (tr("备份聊天数据…"), self._backup),
            (tr("还原聊天数据…"), self._restore),
            (tr("清空全部聊天记录"), self._clear_history),
        ):
            row = QHBoxLayout()
            btn = QPushButton(text)
            btn.setObjectName("settingsAction")
            btn.clicked.connect(slot)
            row.addWidget(btn)
            row.addStretch(1)
            root.addLayout(row)

        root.addStretch(1)
        return _scrollable(page)

    def _refresh_data_dir_label(self) -> None:
        if not hasattr(self, "data_dir_label"):
            return
        try:
            base = os.path.dirname(str(getattr(self.app.history, "path", "") or ""))
        except Exception:  # pragma: no cover - 纯展示，取不到就不显示
            base = ""
        self.data_dir_label.setText(tr('数据目录：{0}').format(base or '（由系统决定）'))

    # ==================================================================
    # 载入 / 应用
    # ==================================================================

    def _load_from_settings(self) -> None:
        s = self.app.settings

        self.user_name.setText(s.user_name)
        self.group_name.setText(s.group)
        self.signature.setText(s.signature)
        self._select_combo(self.absence, int(s.absence))

        self.auto_start.setChecked(bool(getattr(s, "auto_start", False)))
        _idx = self.language.findData(getattr(s, "language", "zh") or "zh")
        if _idx >= 0:
            self.language.setCurrentIndex(_idx)
        self.start_minimized.setChecked(s.start_minimized)
        # —— 系统设置页（§2.33 照原版截图）——
        self.tray_left_click_show.setChecked(
            bool(getattr(s, "tray_left_click_show", False))
        )
        self.run_minimized.setChecked(bool(getattr(s, "run_minimized", True)))
        self.close_to_tray.setChecked(bool(getattr(s, "close_to_tray", False)))
        self.minimize_on_idle.setChecked(
            bool(getattr(s, "minimize_on_idle", True))
        )
        self.auto_check_update.setChecked(
            bool(getattr(s, "auto_check_update", True))
        )
        self.auto_hide_dock.setChecked(s.auto_hide_dock)
        self.no_dock_bottom.setChecked(bool(getattr(s, "no_dock_bottom", False)))
        self.always_on_top.setChecked(s.always_on_top)
        self.save_history.setChecked(s.save_history)
        cfg_store = str(getattr(s, "cfg_store", "xml"))
        (self.cfg_xml if cfg_store != "registry" else self.cfg_registry).setChecked(True)
        self.hotkey_show_window.setText(
            str(getattr(s, "hotkey_show_window", "") or "")
        )
        self.hotkey_boss_key.setText(str(getattr(s, "hotkey_boss_key", "") or ""))
        self.hotkey_recent.setText(str(getattr(s, "hotkey_recent", "") or ""))
        self.system_screenshot_hotkey.setText(
            str(getattr(s, "screenshot_hotkey", "") or "")
        )
        for line, field_name in (
            (self.icon_online, "icon_online"),
            (self.icon_offline, "icon_offline"),
            (self.icon_hide, "icon_hide"),
            (self.icon_msg, "icon_msg"),
        ):
            line.setText(str(getattr(s, field_name, "") or ""))

        self.send_with_enter_index(s.send_with_enter)
        self.close_after_send.setChecked(s.close_after_send)
        self.clear_input_after_close.setChecked(s.clear_input_after_close)
        self.release_after_close.setChecked(s.release_resource_after_close)
        self.notify_on_open.setChecked(s.notify_on_open)
        self.download_dir.setText(s.download_dir)
        self._check_download_dir()
        self.open_folder_after_receive.setChecked(s.open_folder_after_receive)
        self.auto_accept_files.setChecked(s.auto_accept_files)
        self.max_concurrent.setValue(int(s.max_concurrent_transfers))
        self.resume_threshold.setValue(int(s.resume_threshold_kb))
        self.send_speed_limit.setValue(int(s.send_speed_limit))

        self.dedupe_by_host.setChecked(s.dedupe_by_host)
        self.enable_multicast.setChecked(s.enable_multicast)

        self.show_images_in_history.setChecked(s.show_images_in_history)
        self.show_images_in_history.setChecked(s.show_images_in_history)
        self.show_input_state.setChecked(s.show_input_state)
        self.sound_enabled.setChecked(s.sound_enabled)
        self.do_not_disturb.setChecked(bool(s.do_not_disturb))
        self.knock_enabled.setChecked(s.knock_enabled)
        self.screenshot_hotkey.setText(str(getattr(s, "screenshot_hotkey", "") or ""))
        self.screenshot_hide_window.setChecked(
            bool(getattr(s, "screenshot_hide_window", False))
        )
        self.screenshot_hide_delay_ms.setValue(
            int(getattr(s, "screenshot_hide_delay_ms", 220))
        )

        want_ip = str(getattr(s, "bind_ip", "") or "")
        if want_ip and not self._select_combo(self.bind_ip, want_ip):
            # 配的网卡已经不在本机（拔了 / 换了网段）：**显式列出来**，
            # 否则用户看到"自动"会以为自己没设过，设置被静默丢掉。
            self.bind_ip.addItem(tr('{0}（当前不在本机）').format(want_ip), want_ip)
            self.bind_ip.setCurrentIndex(self.bind_ip.count() - 1)
        self.port.setValue(int(s.port))
        self.refresh_interval.setValue(int(s.refresh_interval))
        self.offline_timeout.setValue(int(s.offline_timeout))
        self.ipmsg_compatible.setChecked(s.ipmsg_compatible)
        self.legacy_encoding.setChecked(s.legacy_encoding)
        self.show_peer_version.setChecked(s.show_peer_version)
        self.auto_group.setChecked(bool(getattr(s, "auto_group", True)))

        self._select_combo(self.skin, s.skin)
        self.font_family.setCurrentFont(QFont(s.font_family or self.font().family()))
        self.font_size.setValue(int(s.font_size))
        self._select_combo(self.icon_size, s.icon_size)
        self.opacity.setValue(int(round(max(0.4, min(1.0, s.opacity)) * 100)))

        self.compact_profile.setChecked(s.compact_profile)

        self.extra_subnets.clear()
        for item in getattr(s, "extra_subnets", []) or []:
            self.extra_subnets.addItem(item)
        self.subnet_from.setText("0.0.0.0")
        self.subnet_to.setText("0.0.0.0")
        self.subnet_batch_enabled.setChecked(bool(getattr(s, "subnet_batch_enabled", False)))
        self.subnet_batch_size.setValue(int(getattr(s, "subnet_batch_size", 255) or 255))
        self.subnet_batch_interval.setValue(
            float(getattr(s, "subnet_batch_interval", 3.0) or 3.0)
        )
        self.subnet_ip_list_enabled.setChecked(bool(getattr(s, "subnet_ip_list_enabled", False)))
        self.subnet_ip_list.clear()
        for item in getattr(s, "subnet_ip_list", []) or []:
            self.subnet_ip_list.addItem(item)
        self.subnet_error.setText("")
        self._sync_subnet_enabled()

        self.use_auto_reply.setChecked(s.use_auto_reply)
        self.auto_reply_text.setText(s.auto_reply_text)

    def send_with_enter_index(self, value: bool) -> None:
        """选「Enter 发送」还是「Ctrl+Enter 发送」。"""
        self._select_combo(self.send_with_enter, bool(value))

    def _apply(self) -> None:
        s = self.app.settings
        port_changed = int(self.port.value()) != int(s.port)
        # ★★ 1.9.78（§2.237）：**语言变了要能看出来**。
        #   窗口的文案是构造时求值 `tr()` 的，光改配置不会重画任何一个控件 ——
        #   用户实测「切 English 没反应」就是这么来的（我上一版只重挂了主窗菜单，
        #   设置窗自己和其它已开窗全都没动，看起来就是"没反应"）。
        #   这里记下变化，由主窗决定"重启一次把全部界面按新语言重建"。
        self._language_changed = (self.language.currentData() or "zh") != (
            getattr(s, "language", "zh") or "zh"
        )
        # ★ 1.8.24（§2.113）：用户名**不在这里写**，交给 `set_user_name()`
        #   统一处理（它负责同步协议层 + 发刷新信号）。以前这里写
        #   `user_name=… or s.user_name`，两个副作用：① 只落盘不生效，
        #   界面上永远看不到新名字；② 那个 `or s.user_name` 让"清空昵称"
        #   根本存不下去。
        new_name = self.user_name.text().strip()
        name_changed = new_name != s.user_name

        from ..net.subnet import format_range, parse_range, parse_target

        subnets = []
        for i in range(self.extra_subnets.count()):
            parsed = parse_range(self.extra_subnets.item(i).text())
            if parsed is not None:
                text = format_range(*parsed)
                if text not in subnets:
                    subnets.append(text)
        subnet_ips = []
        for i in range(self.subnet_ip_list.count()):
            parsed_t = parse_target(self.subnet_ip_list.item(i).text())
            if parsed_t is None:
                continue
            host, port = parsed_t
            entry = f"{host}:{port}" if port else host
            if entry not in subnet_ips:
                subnet_ips.append(entry)

        self.app.update_settings(
            group=self.group_name.text().strip() or "我的好友",
            signature=self.signature.text().strip(),
            absence=self.absence.currentData(),
            auto_start=bool(getattr(self, "auto_start", None) and self.auto_start.isChecked()),
            language=(self.language.currentData() or "zh"),
            start_minimized=self.start_minimized.isChecked(),
            # —— 系统设置页（§2.33）——
            tray_left_click_show=self.tray_left_click_show.isChecked(),
            run_minimized=self.run_minimized.isChecked(),
            close_to_tray=self.close_to_tray.isChecked(),
            minimize_on_idle=self.minimize_on_idle.isChecked(),
            auto_check_update=self.auto_check_update.isChecked(),
            auto_hide_dock=self.auto_hide_dock.isChecked(),
            no_dock_bottom=self.no_dock_bottom.isChecked(),
            always_on_top=self.always_on_top.isChecked(),
            save_history=self.save_history.isChecked(),
            cfg_store="registry" if self.cfg_registry.isChecked() else "xml",
            hotkey_show_window=self.hotkey_show_window.text().strip(),
            hotkey_boss_key=self.hotkey_boss_key.text().strip(),
            hotkey_recent=self.hotkey_recent.text().strip(),
            icon_online=self.icon_online.text().strip(),
            icon_offline=self.icon_offline.text().strip(),
            icon_hide=self.icon_hide.text().strip(),
            icon_msg=self.icon_msg.text().strip(),
            send_with_enter=bool(self.send_with_enter.currentData()),
            close_after_send=self.close_after_send.isChecked(),
            clear_input_after_close=self.clear_input_after_close.isChecked(),
            release_resource_after_close=self.release_after_close.isChecked(),
            notify_on_open=self.notify_on_open.isChecked(),
            download_dir=self.download_dir.text().strip() or s.download_dir,
            open_folder_after_receive=self.open_folder_after_receive.isChecked(),
            auto_accept_files=self.auto_accept_files.isChecked(),
            max_concurrent_transfers=int(self.max_concurrent.value()),
            resume_threshold_kb=int(self.resume_threshold.value()),
            send_speed_limit=int(self.send_speed_limit.value()),
            dedupe_by_host=self.dedupe_by_host.isChecked(),
            enable_multicast=self.enable_multicast.isChecked(),
            show_images_in_history=self.show_images_in_history.isChecked(),
            show_input_state=self.show_input_state.isChecked(),
            sound_enabled=self.sound_enabled.isChecked(),
            do_not_disturb=self.do_not_disturb.isChecked(),
            knock_enabled=self.knock_enabled.isChecked(),
            screenshot_hotkey=self.screenshot_hotkey.text().strip(),
            screenshot_hide_window=self.screenshot_hide_window.isChecked(),
            screenshot_hide_delay_ms=int(self.screenshot_hide_delay_ms.value()),
            bind_ip=str(self.bind_ip.currentData() or ""),
            port=int(self.port.value()),
            refresh_interval=int(self.refresh_interval.value()),
            offline_timeout=int(self.offline_timeout.value()),
            ipmsg_compatible=self.ipmsg_compatible.isChecked(),
            legacy_encoding=self.legacy_encoding.isChecked(),
            show_peer_version=self.show_peer_version.isChecked(),
            auto_group=self.auto_group.isChecked(),
            skin=self.skin.currentData(),
            font_family=self.font_family.currentFont().family(),
            font_size=int(self.font_size.value()),
            icon_size=self.icon_size.currentData(),
            opacity=self.opacity.value() / 100.0,
            compact_profile=self.compact_profile.isChecked(),
            extra_subnets=subnets,
            subnet_batch_enabled=self.subnet_batch_enabled.isChecked(),
            subnet_batch_size=int(self.subnet_batch_size.value()),
            subnet_batch_interval=float(self.subnet_batch_interval.value()),
            subnet_ip_list_enabled=self.subnet_ip_list_enabled.isChecked(),
            subnet_ip_list=subnet_ips,
            # 页面上的文案是「不提示」，配置里存的是「提示」—— 取反
            use_auto_reply=self.use_auto_reply.isChecked(),
            auto_reply_text=self.auto_reply_text.text().strip() or s.auto_reply_text,
        )

        if name_changed:
            # 传**原始输入**（可能是空串）：空 = 用系统登录名，由 set_user_name 处理。
            self.app.set_user_name(new_name)
        if port_changed:
            QMessageBox.information(
                self,
                tr("端口已更改"),
                tr('新端口将在下次启动时生效。\n\n重启前请先退出当前实例，否则端口 {0} 仍被占用。').format(self.port.value()),
            )
        self.accept()

    # ==================================================================
    # 小工具
    # ==================================================================

    @staticmethod
    def _select_combo(combo: QComboBox, value) -> bool:
        """按 ``itemData`` 选中；**返回有没有选中**（调用方可能要给"失效值"补一项）。"""
        for i in range(combo.count()):
            if combo.itemData(i) == value:
                combo.setCurrentIndex(i)
                return True
        return False

    # ---- 网段好友IP设置：按钮动作（1.10.15） ----

    def _subnet_err(self, text: str) -> None:
        """页底红字提示（空串清掉）。"""
        self.subnet_error.setText(text)

    def _sync_subnet_enabled(self, *_args) -> None:
        batch_on = bool(getattr(self, "subnet_batch_enabled", None) and self.subnet_batch_enabled.isChecked())
        for w in ("subnet_batch_size", "subnet_batch_interval"):
            widget = getattr(self, w, None)
            if widget is not None:
                widget.setEnabled(batch_on)
        ip_on = bool(getattr(self, "subnet_ip_list_enabled", None) and self.subnet_ip_list_enabled.isChecked())
        widget = getattr(self, "subnet_ip_list", None)
        if widget is not None:
            widget.setEnabled(ip_on)

    def _add_subnet_range(self) -> None:
        from ..net.subnet import format_range, parse_ipv4

        start = parse_ipv4(self.subnet_from.text())
        end = parse_ipv4(self.subnet_to.text())
        if start is None or end is None:
            self._subnet_err(tr("IP 格式不对：请填 0~255 的四段地址，如 192.168.2.10"))
            return
        if start > end:
            self._subnet_err(tr("起始 IP 不能大于结束 IP"))
            return
        count = end - start + 1
        from ..net.subnet import MAX_ADDRESSES

        if count > MAX_ADDRESSES:
            self._subnet_err(tr('范围太大：一次刷新最多 {0} 个地址').format(MAX_ADDRESSES))
            return
        text = format_range(start, end)
        existing = [self.extra_subnets.item(i).text() for i in range(self.extra_subnets.count())]
        if text not in existing:
            self.extra_subnets.addItem(text)
        self._subnet_err("")

    def _remove_subnet_range(self) -> None:
        for item in self.extra_subnets.selectedItems():
            self.extra_subnets.takeItem(self.extra_subnets.row(item))
        self._subnet_err("")

    def _clear_subnets(self) -> None:
        self.extra_subnets.clear()
        self._subnet_err("")

    def _export_subnets(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, tr("导出网段列表"), "linx-subnets.txt", "Text (*.txt)"
        )
        if not path:
            return
        lines = [self.extra_subnets.item(i).text() for i in range(self.extra_subnets.count())]
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + ("\n" if lines else ""))
        except OSError as exc:
            self._subnet_err(tr('导出失败：{0}').format(exc))
            return
        self._subnet_err("")

    def _import_subnets(self) -> None:
        from ..net.subnet import format_range, parse_range

        path, _ = QFileDialog.getOpenFileName(
            self, tr("导入网段列表"), "", "Text (*.txt);;All Files (*)"
        )
        if not path:
            return
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                raw_lines = fh.read().splitlines()
        except OSError as exc:
            self._subnet_err(tr('导入失败：{0}').format(exc))
            return
        existing = {self.extra_subnets.item(i).text() for i in range(self.extra_subnets.count())}
        added = skipped = 0
        for line in raw_lines:
            parsed = parse_range(line)
            if parsed is None:
                if line.strip():
                    skipped += 1
                continue
            text = format_range(*parsed)
            if text not in existing:
                existing.add(text)
                self.extra_subnets.addItem(text)
                added += 1
        self._subnet_err(
            tr('已导入 {0} 条，跳过 {1} 条无效行').format(added, skipped) if skipped else ""
        )

    def _add_subnet_ip(self) -> None:
        from PySide6.QtWidgets import QInputDialog

        from ..net.subnet import parse_target

        text, ok = QInputDialog.getText(
            self, tr("添加指定 IP"), tr("IP 地址（可带端口，如 192.168.2.10:2425）：")
        )
        if not (ok and text.strip()):
            return
        parsed = parse_target(text.strip())
        if parsed is None:
            self._subnet_err(tr('不是合法的 IP（可带端口）：{0}').format(text.strip()))
            return
        host, port = parsed
        entry = f"{host}:{port}" if port else host
        existing = [self.subnet_ip_list.item(i).text() for i in range(self.subnet_ip_list.count())]
        if entry not in existing:
            self.subnet_ip_list.addItem(entry)
        self._subnet_err("")

    def _remove_subnet_ip(self) -> None:
        for item in self.subnet_ip_list.selectedItems():
            self.subnet_ip_list.takeItem(self.subnet_ip_list.row(item))
        self._subnet_err("")

    def _pick_download_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, tr("选择接收文件保存目录"), self.download_dir.text()
        )
        if chosen:
            self.download_dir.setText(chosen)
            self._check_download_dir()

    def _check_download_dir(self) -> None:
        """探测接收目录能否真写进去，写不进去就在下面一行红字说清楚（§2.146）。

        只在**开窗**与**选定目录之后**调用，不挂在 ``textChanged`` 上：
        ``_is_writable`` 会 ``makedirs``，逐字输入会把每个半截路径都建成目录。
        """
        label = getattr(self, "download_hint", None)
        if label is None:
            return
        path = self.download_dir.text().strip()
        label.setStyleSheet("")
        if not path or path.startswith(("\\\\", "//")):
            # 空 = 用默认目录；网络盘不探测（没挂上时会卡十几秒）
            label.setText("")
            return
        from ..store.config import _is_writable  # 局部导入，避免与 config 循环

        if _is_writable(path):
            label.setText("")
            return
        label.setText(
            tr('⚠ 这个目录写不进去，接收的文件和图片会存不下来（{0}），请换一个目录。').format(path)
        )
        label.setStyleSheet("color: #c62828;")

    def _export_settings(self) -> None:
        target, _ = QFileDialog.getSaveFileName(
            self, tr("导出设置"), "linx-settings.json", "JSON (*.json)"
        )
        if target:
            self.app.export_settings(target)
            QMessageBox.information(self, tr("导出完成"), target)

    def _import_settings(self) -> None:
        source, _ = QFileDialog.getOpenFileName(self, tr("导入设置"), "", "JSON (*.json)")
        if source:
            self.app.import_settings(source)
            self._load_from_settings()
            QMessageBox.information(self, tr("导入完成"), tr("已导入设置。"))

    def _backup(self) -> None:
        target, _ = QFileDialog.getSaveFileName(
            self, tr("备份聊天数据"), "linx-backup.db", "SQLite 数据库 (*.db)"
        )
        if target:
            self.app.backup_history(target)
            QMessageBox.information(self, tr("备份完成"), target)

    def _restore(self) -> None:
        source, _ = QFileDialog.getOpenFileName(
            self, tr("还原聊天数据"), "", "SQLite 数据库 (*.db)"
        )
        if not source:
            return
        if QMessageBox.question(
            self, tr("确认还原"), tr("还原会用备份文件覆盖当前的聊天数据，确定继续吗？")
        ) == QMessageBox.Yes:
            self.app.restore_history(source)
            QMessageBox.information(self, tr("还原完成"), tr("数据已还原。"))

    def _clear_history(self) -> None:
        if QMessageBox.warning(
            self,
            tr("确认清空"),
            tr("将删除**全部**聊天记录（联系人和设置保留）。此操作不可撤销。"),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        ) == QMessageBox.Yes:
            self.app.history.clear_history()
            QMessageBox.information(self, tr("已清空"), tr("聊天记录已删除。"))


# --------------------------------------------------------------------------
# 布局辅助
# --------------------------------------------------------------------------


def _open_in_file_manager(path: str) -> None:
    """在文件管理器里打开一个**目录**（"设置系统工作目录：打开"按钮用）。"""
    if not path:
        return
    try:
        if sys.platform == "win32":
            os.startfile(path)  # type: ignore[attr-defined]  # noqa: S606
        elif sys.platform == "darwin":
            import subprocess

            subprocess.Popen(["open", path])  # noqa: S603,S607
        else:
            import subprocess

            subprocess.Popen(["xdg-open", path])  # noqa: S603,S607
    except OSError:
        pass


def _hint(text: str) -> QLabel:
    """灰色的说明文字。

    文案里为了在**源码**里突出关键词写了 ``**加粗**``，但 QLabel 是纯文本，
    星号会原样显示出来（"复写版目前**不发送**这类资料"）。这里统一剥掉 ——
    与其在几十条文案里手写转义，不如让这个唯一的入口负责清理。
    """
    label = QLabel(text.replace("**", ""))
    label.setObjectName("settingsHint")
    label.setWordWrap(True)
    return label


def _with_buttons(widget: QWidget, *buttons) -> QWidget:
    """把一个列表控件和若干按钮并排。"""
    box = QWidget()
    layout = QHBoxLayout(box)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(widget, 1)
    column = QVBoxLayout()
    for text, slot in buttons:
        btn = QPushButton(text)
        btn.setObjectName("settingsAction")
        btn.clicked.connect(lambda _=False, s=slot: s())
        column.addWidget(btn)
    column.addStretch(1)
    layout.addLayout(column)
    return box


def _scrollable(page: QWidget) -> QWidget:
    """把长表单塞进滚动区，避免小屏笔记本上按钮被挤出窗口。"""
    area = QScrollArea()
    area.setObjectName("settingsScroll")
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.NoFrame)
    area.setWidget(page)
    return area
