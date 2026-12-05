"""「表情管理」对话框 —— 分组的修改 / 新增 / 删除 / 移动 / 导入 / 导出。

官网 2013 版新增"表情分组"，教程页（`blog_c0bac9630101aozk`）的操作说明是：

    点击新增分组 → 添加新组后 → **点表情管理进行表情管理面板也可以对表情组
    进行修改、新增、删除、移动，导出等操作** → 导入目录中的表情库，可以选建
    一个目录，把目录中的所有表情文件增加到当前选择的表情组中

所以这个对话框的主体就是「左边选组、右边看这个组的表情、下面一排动作按钮」。
按钮文案尽量照抄原版字符串（`feiq_intel/strings_utf16.txt`）：
``新增分组`` / ``重命名组`` / ``导入目录中的表情库`` / ``导入表情库`` /
``导出表情库`` / ``导出所有表情库`` / ``默认表情组不能删除!``。

⚠️ 与「删除表情」的语义差别：**删除表情只解除登记，不动磁盘上的图片**
（同一张图可能挂在多个组里）；只有分组本身会被删掉。
"""

from __future__ import annotations

import os
from typing import Optional

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import emoticons as emo
from ..i18n import tr

#: 原版那句操作提示（"导入目录中的表情库"的说明）
HINT_TEXT = (
    tr("导入目录中的表情库，可以选建一个目录，把目录中的所有表情文件增加到"
    "当前选择的表情组中。")
)


class EmoticonManagerDialog(QDialog):
    """表情分组管理器。改完**立即落盘**（:class:`EmoticonStore` 自己负责）。"""

    COLUMNS = 8

    def __init__(
        self,
        store: Optional[emo.EmoticonStore] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("表情管理"))
        self.resize(680, 420)
        self._store = store if store is not None else emo.store()

        outer = QVBoxLayout(self)
        outer.setSpacing(6)

        body = QHBoxLayout()
        body.setSpacing(6)

        left = QVBoxLayout()
        left.addWidget(QLabel(tr("表情组")))
        self.group_list = QListWidget()
        self.group_list.setFixedWidth(160)
        self.group_list.currentRowChanged.connect(self._on_group_changed)
        left.addWidget(self.group_list, 1)
        body.addLayout(left)

        right = QVBoxLayout()
        self.title = QLabel("")
        right.addWidget(self.title)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.grid_host = QWidget()
        self.grid = QGridLayout(self.grid_host)
        self.grid.setContentsMargins(4, 4, 4, 4)
        self.grid.setSpacing(4)
        self.scroll.setWidget(self.grid_host)
        right.addWidget(self.scroll, 1)
        body.addLayout(right, 1)

        outer.addLayout(body, 1)

        hint = QLabel(HINT_TEXT)
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#888;font-size:8pt")
        outer.addWidget(hint)

        self.status = QLabel("")
        self.status.setStyleSheet("color:#666;font-size:8pt")
        outer.addWidget(self.status)

        # ---- 动作按钮（文案照抄原版）----
        bar = QHBoxLayout()
        bar.setSpacing(4)
        for text, slot in (
            ("新增分组", self._add_group),
            ("重命名组", self._rename_group),
            ("删除", self._remove_group),
            ("上移", lambda: self._move_group(-1)),
            ("下移", lambda: self._move_group(1)),
            ("导入目录中的表情库", self._import_folder),
            ("导出表情库", self._export_group),
            ("导出所有表情库", self._export_all),
        ):
            button = QPushButton(text)
            button.clicked.connect(lambda _=False, fn=slot: fn())
            bar.addWidget(button)
        bar.addStretch(1)
        close = QPushButton(tr("关闭"))
        close.clicked.connect(self.accept)
        bar.addWidget(close)
        outer.addLayout(bar)

        self.reload()

    # ------------------------------------------------------------------

    def reload(self, keep: Optional[int] = None) -> None:
        """重建左侧组列表与右侧表情网格。"""
        row = self.group_list.currentRow() if keep is None else keep
        self.group_list.blockSignals(True)
        self.group_list.clear()
        for index, name in enumerate(self._store.group_names()):
            count = self._store.count(index)
            item = QListWidgetItem(f"{name} ({count})")
            if index == 0:
                item.setToolTip(tr("默认表情组：不能删除、不能改名"))
            self.group_list.addItem(item)
        self.group_list.blockSignals(False)
        if not self._store.group_names():
            self.group_list.setCurrentRow(-1)
        else:
            self.group_list.setCurrentRow(min(max(row, 0), self.group_list.count() - 1))
        self._refresh_grid()

    def _current_group(self) -> int:
        return self.group_list.currentRow()

    def _on_group_changed(self, _row: int) -> None:
        self._refresh_grid()

    def _refresh_grid(self) -> None:
        while self.grid.count():
            item = self.grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        index = self._current_group()
        if index < 0:
            self.title.setText("")
            return
        faces = self._store.faces(index)
        name = self._store.group_names()[index]
        self.title.setText(tr('{0} —— {1} 个图片表情').format(name, len(faces)))
        for position, path in enumerate(faces):
            button = QToolButton()
            button.setAutoRaise(True)
            icon = QIcon(path)
            button.setIcon(icon)
            button.setIconSize(QSize(28, 28))
            if icon.isNull():
                button.setText("🖼")
            button.setToolTip(tr('{0}\n右键：移出本组').format(os.path.basename(path)))
            button.setContextMenuPolicy(Qt.CustomContextMenu)
            button.customContextMenuRequested.connect(
                lambda point, p=path, b=button: self._face_menu(p, b, point)
            )
            self.grid.addWidget(
                button, position // self.COLUMNS, position % self.COLUMNS
            )
        if not faces:
            empty = QLabel(tr("这个分组里还没有图片表情。用「导入目录中的表情库」加一批。"))
            empty.setStyleSheet("color:#888;font-size:8pt")
            self.grid.addWidget(empty, 0, 0, 1, self.COLUMNS)

    # ------------------------------------------------------------------

    def _face_menu(self, path: str, button: QToolButton, point) -> None:
        menu = QMenu(self)
        act = menu.addAction(tr('从本组删除（{0}）').format(os.path.basename(path)))
        # QMenu.addAction(QAction) 对无 parent 的动作不接管所有权 ⇒ 必须给 parent
        act.setParent(menu)
        if menu.exec(button.mapToGlobal(point)) is not act:
            return
        if self._store.remove_face(self._current_group(), path):
            self.status.setText(tr("已删除表情!"))
            self.reload()

    def _add_group(self) -> None:
        name, ok = QInputDialog.getText(self, tr("新增分组"), tr("分组名称:"))
        if not ok:
            return
        error = self._store.add_group(name)
        if error:
            QMessageBox.information(self, tr("新增分组"), error)
            return
        self.status.setText(tr('已新增分组「{0}」').format(name.strip()))
        self.reload(self._store.index_of(name.strip()))

    def _rename_group(self) -> None:
        index = self._current_group()
        if index < 0:
            QMessageBox.information(self, tr("重命名组"), tr("您还没有选择要修改的组名称。"))
            return
        current = self._store.group_names()[index]
        name, ok = QInputDialog.getText(self, tr("重命名组"), tr("组名称:"), text=current)
        if not ok:
            return
        error = self._store.rename_group(index, name)
        if error:
            QMessageBox.information(self, tr("重命名组"), error)
            return
        self.status.setText(tr('已重命名为「{0}」').format(name.strip()))
        self.reload(index)

    def _remove_group(self) -> None:
        index = self._current_group()
        if index < 0:
            QMessageBox.information(self, tr("删除分组"), tr("您还没有选择要删除的分组!"))
            return
        name = self._store.group_names()[index]
        if QMessageBox.question(
            self, tr("删除分组"), tr('您是否真的要从移除分组 {0} ?').format(name)
        ) != QMessageBox.Yes:
            return
        error = self._store.remove_group(index)
        if error:
            QMessageBox.information(self, tr("删除分组"), error)
            return
        self.status.setText(tr('已删除分组「{0}」').format(name))
        self.reload(max(0, index - 1))

    def _move_group(self, delta: int) -> None:
        index = self._current_group()
        if index < 0:
            return
        if not self._store.move_group(index, delta):
            self.status.setText(tr("默认表情组不能移动 / 已经到边上了"))
            return
        self.reload(index + delta)

    def _import_folder(self) -> None:
        index = self._current_group()
        if index < 0:
            QMessageBox.information(self, tr("导入目录中的表情库"), tr("请先选择一个表情组。"))
            return
        folder = QFileDialog.getExistingDirectory(self, tr("导入目录中的表情库"))
        if not folder:
            return
        if not emo.folder_faces(folder):
            QMessageBox.information(self, tr("导入表情库"), tr("导入失败,未发现表情文件"))
            return
        ok, fail = self._store.import_folder(folder, index)
        self.status.setText(
            tr('成功增加了 {0} 个表情至表情库.').format(ok)
            + (tr(' {0} 个增加失败!').format(fail) if fail else "")
        )
        self.reload(index)

    def _export_group(self) -> None:
        index = self._current_group()
        if index < 0:
            return
        folder = QFileDialog.getExistingDirectory(self, tr("导出表情库"))
        if not folder:
            return
        ok, fail = self._store.export_group(index, folder)
        self.status.setText(
            tr('成功导出 {0} 个表情!').format(ok)
            + (tr(', {0} 个表情导出失败!').format(fail) if fail else "")
        )

    def _export_all(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, tr("导出所有表情库"))
        if not folder:
            return
        ok, fail = self._store.export_all(folder)
        self.status.setText(
            tr('成功导出 {0} 个表情!').format(ok)
            + (tr(', {0} 个表情导出失败!').format(fail) if fail else "")
        )
