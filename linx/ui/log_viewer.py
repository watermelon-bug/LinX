"""运行日志查看窗口（§2.35）。

以前"日志"只是主窗状态栏的一行文字，**6 秒自动消失**，无边框窗口上还
常常看不见 —— 让用户"把日志发我"根本无从下手。这里给一个真正的窗口：
直接读 ``data_dir()/linx.log`` 的尾部，可复制、可打开所在文件夹。
"""

from __future__ import annotations

import os

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)
from ..i18n import tr

#: 一次最多显示多少行（日志文件可能很大，只取尾部）
_TAIL_LINES = 400


def log_file_path() -> str:
    """日志文件路径（与 ``main.setup_logging`` 同一约定）。"""
    from ..store.config import data_dir

    return os.path.join(data_dir(), "linx.log")


class LogViewer(QDialog):
    """只读的日志查看器。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("运行日志"))
        self.resize(760, 460)
        self.setWindowFlags(
            self.windowFlags()
            | Qt.WindowMinimizeButtonHint
            | Qt.WindowMaximizeButtonHint
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        self.path_label = QLabel()
        self.path_label.setObjectName("logPath")
        self.path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        root.addWidget(self.path_label)

        self.view = QPlainTextEdit()
        self.view.setReadOnly(True)
        self.view.setLineWrapMode(QPlainTextEdit.NoWrap)
        font = QFont("Consolas")
        font.setStyleHint(QFont.Monospace)
        font.setPointSize(9)
        self.view.setFont(font)
        root.addWidget(self.view, 1)

        bar = QHBoxLayout()
        bar.addStretch(1)
        refresh = QPushButton(tr("刷新"))
        refresh.clicked.connect(self.reload)
        bar.addWidget(refresh)
        copy_all = QPushButton(tr("复制全部"))
        copy_all.clicked.connect(self._copy_all)
        bar.addWidget(copy_all)
        open_dir = QPushButton(tr("打开日志文件夹"))
        open_dir.clicked.connect(self._open_dir)
        bar.addWidget(open_dir)
        close = QPushButton(tr("关闭"))
        close.clicked.connect(self.close)
        bar.addWidget(close)
        root.addLayout(bar)

        self.reload()

    # ------------------------------------------------------------------

    def reload(self) -> None:
        path = log_file_path()
        self.path_label.setText(tr('日志文件：{0}').format(path))
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
        except OSError as exc:
            self.view.setPlainText(tr('（读取日志失败：{0}）').format(exc))
            return
        tail = lines[-_TAIL_LINES:]
        self.view.setPlainText("".join(tail))
        # 滚到底部：用户最关心的是最新发生的事
        scrollbar = self.view.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def _copy_all(self) -> None:
        QApplication.clipboard().setText(self.view.toPlainText())

    def _open_dir(self) -> None:
        """在系统文件管理器里打开数据目录。

        ★ 不能直接用 ``os.startfile``（§2.45）：那是 **Windows 专有**的，
        Linux/macOS 上连属性都不存在 ⇒ 抛的是 ``AttributeError``，
        而这里原本只 ``except OSError`` —— 于是"点了没反应"且没有任何线索
        （打包版无控制台，槽函数里的异常完全静默）。
        统一走 :func:`linx.ui.widgets.reveal_in_file_manager`，它按平台分发
        并且自己吞掉所有异常。
        """
        from ..store.config import data_dir
        from .widgets import reveal_in_file_manager

        reveal_in_file_manager(data_dir())
