"""「文件传送监视」窗口 —— 原版聊天窗右栏「监视」按钮 / 主菜单
``文件传送监视(&F)`` 打开的那个窗（§2.29，按用户提供的原版截图逐项对齐）。

原版帮助原文（``feiq_intel/strings_utf16.txt`` 12209 行）::

    如果要查看发送的文件进度，可以选择发送文件栏旁边的**文件监视按钮**
    进行查看。在**文件监视对话框**中即可以查看文件发送状态，也可以取消
    用户还没有接收的文件。

布局照抄原版截图：

  * 表格六列：``序号 / 文件 / 大小 / 进度状态 / 发送用户 / 发送时间``；
  * 底排一行：``发送文件网速限制(0-10000,0不限制,值越大速度越小)`` +
    输入框 + 「应用限速值」「删除」「重新发送选择的文件」「关闭」。

窗口是**非模态**的：原版这个窗就是监视用的，开着它照样能聊天传文件。
实例挂在主窗口上（``parent=self``），随主窗口一起销毁 —— 这样信号连接
不会因为"对话框对象被回收、C++ 对象已删除"而炸掉。
"""

from __future__ import annotations

import time
from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..model.message import Direction, TransferState
from ..net.transfer import (
    LIMIT_RANGE,
    format_rate,
    limit_to_bytes_per_second,
)
from .theme import Palette
from .widgets import make_number_spin
from ..i18n import tr, TrTable

#: 表格列（原版截图逐列照抄）
MONITOR_COLUMNS = TrTable([tr("序号"), tr("文件"), tr("大小"), tr("进度状态"), tr("发送用户"), tr("发送时间")])

#: 底排那行说明 —— **照抄原版**（``feiq_intel/strings_utf16.txt`` 8821 行）。
LIMIT_LABEL = tr("发送文件网速限制(0-10000,0不限制,值越大速度越小)")

_STATE_TEXT = TrTable({
    TransferState.PENDING: tr("排队中"),
    TransferState.ACTIVE: tr("正在发送"),
    TransferState.PAUSED: tr("已暂停"),
    TransferState.DONE: tr("已完成"),
    TransferState.FAILED: tr("失败"),
    TransferState.CANCELLED: tr("已取消"),
})


def _progress_text(task) -> str:
    """进度列文案。

    ★★ 1.10.12（用户 2026-12-11 的 deepin 日志）：
    ``ValueError: Invalid format specifier ':.0f' for object of type 'float'``
    —— 翻译串写成了 ``{0::.0f}``（多了一个冒号），只有**发送方向且状态为
    ACTIVE/PENDING** 时才会走到，所以平时不报、一发文件就炸，
    然后这一行永远填不上（用户在传输面板看不到"对方接收中"）。

    抽成纯函数，配上 tests/test_transfer_monitor.py，避免再被字符串手滑坑到。
    """
    state = _STATE_TEXT.get(task.state, str(task.state))
    outgoing = task.direction == Direction.OUT
    if task.state in (TransferState.ACTIVE, TransferState.PENDING):
        # 进度状态：原版这一列就是"文字进度"（截图里是空表看不出来，
        # 按帮助原文"查看文件发送状态"给 状态+百分比）。
        # §2.64 用户要"能看见**对方**接收情况" ⇒ 发送方向的百分比就是
        # 对端已确认收到的比例，措辞里直接点明"对方"。
        if outgoing:
            return tr('对方接收中（{0:.0f}%）').format(task.percent)
        return f"{state}（{task.percent:.0f}%）"
    if outgoing and task.state == TransferState.DONE:
        return "对方已接收"
    return state


class TransferMonitorDialog(QDialog):
    """「文件传送监视」窗口。"""

    #: 窗口的最小尺寸下限。**只是下限** —— 真正的下限由布局算出来
    #: （底排 = 长提示 label + 限速框 + 4 颗按钮，约 890px 宽），
    #: 在 :meth:`showEvent` 里取两者较大值（§2.50）。
    MIN_WIDTH = 760
    MIN_HEIGHT = 440

    def __init__(
        self,
        app,
        *,
        palette: Palette,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.app = app
        self.palette = palette
        # ★ 标题带版本号（§2.35）：用户排查时能一眼确认自己跑的是哪一版，
        #   省掉"我明明修了"和"我明明更新了"之间的扯皮。
        from .. import __version__

        self.setWindowTitle(tr('文件传送监视 - LinX {0}').format(__version__))
        # ★ 尺寸必须**放得下底排**（§2.35 用户实测"限速框没法录入"）：
        #   写死过 760×430，底排溢出到窗口边界之外，限速框有一半画在窗口外。
        #   现在给一个够用的默认值，showEvent 里再按布局 minimum 兜底放大。
        self.resize(820, 470)
        self.setMinimumSize(self.MIN_WIDTH, self.MIN_HEIGHT)
        # §2.31：监视窗要能**最大化** —— QDialog 默认标题栏只有关闭按钮，
        # 补上最小化/最大化（最大化后表格拉伸，「文件」列吃剩余宽度）。
        self.setWindowFlags(
            self.windowFlags()
            | Qt.WindowMinimizeButtonHint
            | Qt.WindowMinMaxButtonsHint
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(4)

        self.table = QTableWidget(0, len(MONITOR_COLUMNS))
        self.table.setHorizontalHeaderLabels(MONITOR_COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(True)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeToContents)
        # 「文件」吃剩余宽度，其余按内容自适应（原版同款观感）
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        root.addWidget(self.table, 1)

        # -- 底排：限速 + 应用限速值 + 删除 + 重新发送选择的文件 + 关闭 --
        bar = QHBoxLayout()
        bar.setSpacing(4)
        limit_label = QLabel(LIMIT_LABEL)
        # §2.50：**不要**给它 setMinimumWidth(120) —— 那是 §2.35 为了把窗口压窄
        # 做的妥协，代价是提示文字被硬裁成"发送文件网速限制(0-10000,0不限制,值越"，
        # 而原版是完整显示的。现在保留它的自然宽度（QLabel 的 minimumSizeHint
        # 就是整行文字宽），窗口在 showEvent 里按布局最小宽自动放宽。
        limit_label.setToolTip(LIMIT_LABEL)
        # ★ 点提示文字也算点输入框（用户"点录入框没反应"的真实操作习惯：
        #   很多人点那行长长的说明文字）。用 buddy 让点击自动聚焦到输入框。
        bar.addWidget(limit_label)

        self.limit_spin = make_number_spin(
            minimum=0,
            maximum=LIMIT_RANGE,
            step=100,
            zero_text="不限制",
            tooltip=LIMIT_LABEL,
            width=110,
            no_buttons=True,
        )
        # §2.31：用户反馈 64px 太小看不清值、上下箭头碍事 ——
        # 去掉自带的步进箭头（NoButtons）并加宽，值右对齐好读。
        self.limit_spin.setAlignment(Qt.AlignRight)
        # 点击文字标签/整行都聚焦到输入框（buddy 是 Qt 原生联动）
        limit_label.setBuddy(self.limit_spin)
        bar.addWidget(self.limit_spin)

        # 输入后立刻显示"已生效：1.1 MB/s"（§2.49）—— 参数本身是"值越大越慢"
        # 的延迟量，不翻译成速率的话，用户根本不知道自己限成了多少。
        self.limit_state = QLabel("")
        self.limit_state.setObjectName("limitState")
        self.limit_state.setMinimumWidth(120)
        self.limit_state.setToolTip(
            tr("当前生效的等效发送速率（按每秒能发出的字节数折算）")
        )
        bar.addWidget(self.limit_state)

        # ★ 输入**即时生效**（§2.35）：以前必须再点「应用限速值」，
        #   用户输完以为没生效 = "没法录入限速"。按钮保留（原版同款）。
        self.limit_spin.valueChanged.connect(self._apply_limit)
        self.limit_spin.setValue(int(getattr(app, "send_speed_limit", 0) or 0))
        self._show_limit_state(self.limit_spin.value())

        self.apply_btn = QPushButton(tr("应用限速值"))
        self.apply_btn.setToolTip(LIMIT_LABEL)
        self.apply_btn.clicked.connect(self._apply_limit)
        bar.addWidget(self.apply_btn)

        self.delete_btn = QPushButton(tr("删除"))
        self.delete_btn.setToolTip(tr("从列表里移除选中的传输记录"))
        self.delete_btn.clicked.connect(self._delete_selected)
        bar.addWidget(self.delete_btn)

        self.resend_btn = QPushButton(tr("重新发送选择的文件"))
        self.resend_btn.setToolTip(tr("把选中的发送任务重新发给对方"))
        self.resend_btn.clicked.connect(self._resend_selected)
        bar.addWidget(self.resend_btn)

        self.close_btn = QPushButton(tr("关闭"))
        self.close_btn.clicked.connect(self.close)
        bar.addWidget(self.close_btn)
        root.addLayout(bar)

        # 增量刷新：进度回调一个块一次，别整表重建
        app.transferUpdated.connect(self._on_transfer)
        self._rows: dict[str, int] = {}

    # ------------------------------------------------------------------

    def refresh(self) -> None:
        """整表重建（打开窗口 / 删除行后调用）。"""
        tasks = sorted(
            self.app.all_transfers(),
            key=lambda t: t.started_at or 0,
            reverse=True,  # 新任务排在上面
        )
        self._rows.clear()
        self.table.setRowCount(len(tasks))
        for row, task in enumerate(tasks):
            self._rows[task.uid] = row
            self._fill_row(row, task)

    def update_task(self, task) -> None:
        """增量更新一行（进度回调高频调用）。"""
        row = self._rows.get(task.uid)
        if row is None or row >= self.table.rowCount():
            self.refresh()
            return
        self._fill_row(row, task)

    def _fill_row(self, row: int, task) -> None:
        peer = self.app.peer(task.peer_ip)
        peer_label = peer.display_name if peer else task.peer_ip
        started = time.strftime(
            "%H:%M:%S", time.localtime(task.started_at)
        ) if task.started_at else ""
        progress = _progress_text(task)
        values = [
            str(row + 1),
            task.attachment.name,
            task.attachment.human_size(),
            progress,
            peer_label,
            started,
        ]
        for col, text in enumerate(values):
            item = self.table.item(row, col)
            if item is None:
                item = QTableWidgetItem()
                self.table.setItem(row, col, item)
            item.setText(text)
            item.setData(Qt.UserRole, task.uid)
            if col == 3 and task is not None and task.state == TransferState.FAILED:
                item.setToolTip(task.error or "传输失败")

    def _selected_uids(self) -> list[str]:
        out: list[str] = []
        selection = self.table.selectionModel()
        if selection is None:
            return out
        for index in selection.selectedRows():
            row = index.row()
            if 0 <= row < self.table.rowCount():
                item = self.table.item(row, 0)
                if item is not None and item.data(Qt.UserRole):
                    out.append(str(item.data(Qt.UserRole)))
        return out

    def showEvent(self, event) -> None:  # noqa: N802
        """每次显示：刷新表格 + 按布局最小尺寸兜底放大（§2.35 / §2.50）。

        ⚠️ 这个类里**只能有一个** ``showEvent`` —— 之前有两个，后一个把前一个
        覆盖掉了，于是"按最小尺寸放大"那段从来没跑过，底排的长提示文字被硬裁
        （用户截图：`发送文件网速限制(0-10000,0不限制,值越` 就断了）。
        """
        self.refresh()
        # ★ 不再 setValue 重置：窗口重新显示（最小化还原/切回来）会把
        #   用户**正在输入**的限速值冲掉，看起来就是"录不进去"（§2.35）。
        super().showEvent(event)
        hint = self.minimumSizeHint()
        # 显式 setMinimumSize 会**挡住**布局把最小宽顶上去，所以这里连
        # 最小尺寸一起放开到布局的真实需求，提示文字才不会被裁。
        self.setMinimumSize(
            max(self.MIN_WIDTH, hint.width()), max(self.MIN_HEIGHT, hint.height())
        )
        if self.width() < hint.width() or self.height() < hint.height():
            self.resize(
                max(self.width(), hint.width()),
                max(self.height(), hint.height()),
            )

    def _show_limit_state(self, value: int) -> None:
        """把"值越大越慢"的参数翻译成速率显示（§2.49）。"""
        if not hasattr(self, "limit_state"):
            return
        self.limit_state.setText(
            "已生效：" + format_rate(limit_to_bytes_per_second(value))
        )

    def _apply_limit(self, *_ignored) -> None:
        """限速值一变就立刻生效（§2.31/§2.35），并显示等效速率（§2.49）。

        ``valueChanged`` 带 int、``clicked`` 带 bool —— 一律忽略参数，以控件
        为准，免得两个信号拿到的值互相打架。
        """
        value = int(self.limit_spin.value())
        self.app.set_send_speed_limit(value)
        self._show_limit_state(value)

    def _delete_selected(self) -> None:
        """「删除」：把选中的传输记录从列表里移除（不影响对方接收）。"""
        uids = self._selected_uids()
        for uid in uids:
            self.app.engine.remove_task(uid)
        if uids:
            self.refresh()

    def _resend_selected(self) -> None:
        """「重新发送选择的文件」：把选中的发送任务再发一遍。"""
        for uid in self._selected_uids():
            self.app.resend_transfer(uid)
        self.refresh()

    def _on_transfer(self, task) -> None:
        # 只更新对应的那一行 —— 行序按开始时间倒排，整表重建会让
        # 用户正在看的那行跑到别处去。
        self.update_task(task)

    # ------------------------------------------------------------------

    def apply_palette(self, palette: Palette) -> None:
        self.palette = palette
