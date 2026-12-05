# -*- coding: utf-8 -*-
"""消息区右键菜单 —— **单聊窗与群聊窗共用**（§2.72 / §2.163）。

为什么单独一个模块：这套菜单原来只写在 :mod:`linx.ui.chat_window` 里，
群聊窗没有接 ``customContextMenuRequested`` ⇒ 群图右键弹的是
``QTextBrowser`` 的默认菜单（只有复制/全选），**没有「另存为...」**。
用户因此报「群聊收到图片没有保存功能」—— 拖出（§2.44）其实两窗共用同一个
``MessageView``，缺的只是这个右键入口。抽出来两边用，避免再次各写一份、
以后又只修一边。

文案逐字照原版 3.0.0.1 的字符串表，别改标点/半全角：
``复制(&C)`` / ``复制成图片格式(&B)`` / ``查看和编辑图片内容(&E)`` /
``全选(&A)`` / ``消空内容(&C)`` / ``另存为...(&S)`` / ``添加到表情库(&T)``。
"""

from __future__ import annotations

import os
import shutil
import tempfile

from PySide6.QtCore import QMimeData, QUrl
from PySide6.QtWidgets import QApplication, QFileDialog, QMenu, QMessageBox

from . import emoticons as emo
from ..i18n import tr, TrTable

#: 文本区右键菜单（原版 3 项，中间各一条分隔线）。**逐字照抄**现有单聊窗，
#: 助记符 ``(&C)`` 不能省 —— 界面上它显示成带下划线的字母。
TEXT_MENU_ENTRIES: tuple = TrTable((
    (tr("复制(&C)"), "copy"),
    None,
    (tr("全选(&A)"), "select_all"),
    None,
    (tr("消空内容(&C)"), "clear"),
))

#: 图片右键菜单（原版 7 项）。``另存为...`` 是**三个点在前**、助记字母在后，
#: 界面上显示成 ``另存为...(S)``；写成 ``另存为(&S)...`` 会变成 ``另存为(S)...``。
#: 只有前 6 项之间有分隔线，``另存为`` 与 ``添加到表情库`` 之间**没有**。
IMAGE_MENU_ENTRIES: tuple = TrTable((
    (tr("复制(&C)"), "copy"),
    None,
    (tr("复制成图片格式(&B)"), "copy_bitmap"),
    None,
    (tr("查看和编辑图片内容(&E)"), "view"),
    None,
    (tr("全选(&A)"), "select_all"),
    None,
    (tr("消空内容(&C)"), "clear"),
    None,
    (tr("另存为...(&S)"), "save_as"),
    (tr("添加到表情库(&T)"), "to_faces"),
))

#: 按位图重编码保存的后缀（其余后缀原样拷字节）
BITMAP_SAVE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".bmp"})


def copy_image_file(uid: str, view) -> None:
    """「复制」= 图进剪贴板（**位图 + 文件**），不再塞一行路径文本。

    ★ 1.9.31（§2.173）用户：`右键点击消息接收区的图片选择复制，应该复制图片，
    而不是复制图片的完整路径。`

    以前这里是 ``setUrls(...) + setText(path)``：文件 URL 有了，但**还额外写了
    纯文本路径** ⇒ 粘到输入框 / 记事本 / 任何"优先取文本"的地方，出来的是一行
    ``C:\\Users\\...\\接收文件\\xxx.jpg``。现在三种格式里只留两种：

      * 位图（Windows 上是 ``CF_DIB``）—— 粘进 Word / 画图 / 聊天窗就是那张图；
      * 文件 URL（``CF_HDROP``）—— 粘到资源管理器仍然是一个文件，这条不能丢；
      * **纯文本不写了** —— 它正是"粘出来是路径"的元凶。

    位图读不出来（坏图 / 特殊编码）时退回只放文件 URL：功能不许凭空消失。
    """
    path = view.image_path(uid)
    if not path or not os.path.isfile(path):
        return
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(path)])
    image = view.image_bitmap(uid)
    if not image.isNull():
        mime.setImageData(image)
    QApplication.clipboard().setMimeData(mime)


def copy_image_bitmap(uid: str, view, parent=None) -> None:
    """「复制成图片格式」= 位图进剪贴板（CF_DIB），可粘进 Word / 画图。"""
    image = view.image_bitmap(uid)
    if image.isNull():
        QMessageBox.warning(parent, tr("复制图片"), tr("这张图片读不出位图，复制不了。"))
        return
    QApplication.clipboard().setImage(image)


def show_image_content(uid: str, view, parent=None) -> None:
    """「查看和编辑图片内容」= 原版那个「编辑图片」窗口（看图 + 标注 + 另存）。"""
    image = view.image_bitmap(uid)
    if image.isNull():
        QMessageBox.warning(parent, tr("查看图片"), tr("这张图片读不出位图，打不开。"))
        return
    from .screenshot import ScreenshotPreview

    # ★★ 1.9.75（§2.229）：**不能 `exec()`**。§2.74 的老规矩（独立顶层窗 /
    #   show() 不 exec() / 单例复用）对这里同样成立 —— 模态会把调用方的事件
    #   循环整个吞掉：双击图片后聊天窗"冻住"，离屏测试更是直接卡死
    #   （整份测试套件跑不完就是它）。
    old = getattr(view, "_image_content_dialog", None)
    if old is not None:
        try:
            old.close()
            old.deleteLater()
        except RuntimeError:
            pass
    dlg = ScreenshotPreview(image, parent, send_label="关闭")
    dlg.setWindowTitle(tr("查看和编辑图片内容"))
    view._image_content_dialog = dlg       # 不挂引用会被 GC 掉，窗口闪一下就没了
    dlg.show()
    dlg.raise_()
    dlg.activateWindow()


def save_image_as(uid: str, view, parent=None) -> None:
    """「另存为…」：位图按所选后缀重编码；读不出位图的（GIF 动图等）原样拷字节。"""
    path = view.image_path(uid)
    if not path or not os.path.isfile(path):
        return
    stem, ext = os.path.splitext(os.path.basename(path))
    if ext.lower() not in BITMAP_SAVE_EXTS:
        ext = ".png"
    folder = os.path.join(os.path.expanduser("~"), "Pictures")
    if not os.path.isdir(folder):
        folder = os.path.expanduser("~")
    target, _ = QFileDialog.getSaveFileName(
        parent,
        tr("另存图片"),
        os.path.join(folder, stem + ext),
        "图片 (*.png *.jpg *.jpeg *.bmp);;所有文件 (*.*)",
    )
    if not target:
        return
    suffix = os.path.splitext(target)[1].lower()
    image = view.image_bitmap(uid)
    ok = False
    if not image.isNull() and suffix in BITMAP_SAVE_EXTS:
        ok = image.save(target)
    if not ok:
        try:
            shutil.copyfile(path, target)
            ok = True
        except OSError as exc:
            QMessageBox.warning(parent, tr("另存图片"), tr('保存失败：{0}').format(exc))
            return
    # 成功不弹框（原版也是静默的）：文件已经在用户选的位置了


def add_image_to_faces(uid: str, view, parent=None) -> None:
    """「添加到表情库」：登记进默认表情组（会复制进 CustomFace 目录）。

    飞秋发来的图可能存成 ``.img``（LZW! 压缩），表情白名单不认这个后缀，
    先重编码成 PNG 再入库，否则"加进去了但是一张空白"。
    """
    path = view.image_path(uid)
    image = view.image_bitmap(uid)
    if image.isNull():
        QMessageBox.warning(parent, tr("添加到表情库"), tr("这张图片读不出位图，加不进去。"))
        return
    source = path
    if os.path.splitext(path)[1].lower() not in emo.FACE_EXTENSIONS:
        tmp_dir = tempfile.mkdtemp(prefix="linx-face-")
        source = os.path.join(
            tmp_dir, os.path.splitext(os.path.basename(path))[0] + ".png"
        )
        if not image.save(source, "PNG"):
            QMessageBox.warning(parent, tr("添加到表情库"), tr("转成 PNG 失败，加不进去。"))
            return
    added, failed = emo.store().add_faces([source], 0)
    if added:
        QMessageBox.information(parent, tr("添加到表情库"), tr("已添加到「默认」表情组。"))
    elif failed:
        QMessageBox.warning(parent, tr("添加到表情库"), tr("添加失败：图片可能已损坏。"))


def _popup(parent, view, entries, handlers, enabled, pos) -> None:
    menu = QMenu(parent)
    for entry in entries:
        if entry is None:
            menu.addSeparator()
            continue
        text, key = entry
        action = menu.addAction(text, handlers[key])
        if key in enabled:
            action.setEnabled(enabled[key])
    menu.exec(view.viewport().mapToGlobal(pos))


def show_text_menu(parent, view, pos, *, on_clear) -> None:
    """文本区右键菜单（复制 / 全选 / 消空内容）。"""
    _popup(
        parent,
        view,
        TEXT_MENU_ENTRIES,
        {
            "copy": view.copy,
            "select_all": view.selectAll,
            "clear": on_clear,
        },
        {
            # 原版：没选中就没有可"复制"的东西；消息区空着时"全选"也是灰的
            "copy": view.textCursor().hasSelection(),
            "select_all": not view.document().isEmpty(),
        },
        pos,
    )


def show_image_menu(parent, view, uid: str, pos, *, on_clear) -> None:
    """图片右键菜单 —— 7 项，顺序 / 文案 / 分隔线全照原版（§2.72）。"""
    _popup(
        parent,
        view,
        IMAGE_MENU_ENTRIES,
        {
            "copy": lambda: copy_image_file(uid, view),
            "copy_bitmap": lambda: copy_image_bitmap(uid, view, parent),
            "view": lambda: show_image_content(uid, view, parent),
            "select_all": view.selectAll,
            "clear": on_clear,
            "save_as": lambda: save_image_as(uid, view, parent),
            "to_faces": lambda: add_image_to_faces(uid, view, parent),
        },
        {},
        pos,
    )
