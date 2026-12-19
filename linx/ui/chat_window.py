"""聊天窗口 —— 按原版飞秋（2013 正式版）的界面重做。

原版聊天窗从外到内是四层：

  * **顶部**：一排**无文字**的小图标工具条
  * **中间左**：消息区。是**连续文本流**，没有气泡、没有头像，
    消息头一行「发送者 时间」—— **收到的蓝色、发出的绿色**（照原版截图
    采样，§2.13），正文另起一行并**缩进一个字宽**；消息区顶部有一条
    「点击此处聊天窗口显示最近历史消息记录」蓝色链接
  * **中间右**：对方资料（用户名 / 主机 / 登录名 / 组名 / IP地址 +
    对方形象照片折叠）在上，「发送文件监视」在下；
    「要接收的文件」平时**不占位**，收到邀约时出现在右栏最顶部
  * **底部**：一行编辑工具栏（字体 / 颜色 / 表情 / **窗口抖动**）、输入框，
    右下角固定「关闭(C)」「发送(S) ▾」—— 发送按钮带下拉，可勾"发送后关闭"

**文件不走模态框，全在右侧两块列表里**（这是原版行为，也是用户明确要求的）：

  * 把文件**拖进聊天窗**（或点工具条的"发送文件"，或右下队列那儿点
    "添加文件 / 添加文件夹"）**不会立刻发出**，
    而是进右下「发送文件监视」——也就是**待发送队列**；
    再点「发送(S)」才连文本一起发给对方。发送队列的行状态是"待发送"。
  * 对方发来文件时**不弹接收确认框**，邀约直接落在右上「要接收的文件」，
    消息区同时出现一条红字提示；用户在右侧点「接收 / 全部接收 / 另存 /
    全部另存 / 拒收」。列表里的行状态是"等待接收"。

复写版此前是"顶部文字工具条 + 微信式气泡 + 底部单按钮 + 收文件弹模态框"，
功能都在但样子不像。这里按截图重排，同时保留全部既有行为：窗口抖动、
截图、聊天记录、"正在输入"提示、离线直接判失败。

配色**不写死**原版的青绿色 —— 走当前皮肤的 palette（用户要求"跟随主程序
当前皮肤"），图标也是现画的单色矢量图，换肤时一并换色。

窗口本身不持有网络逻辑：所有动作都通过信号交给 :class:`LinxApp`，
这样同一个聊天窗口可以被多开、也可以被测试替身驱动。
"""

from __future__ import annotations

import logging
import os
import time
from typing import Optional

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QCursor,
    QGuiApplication,
    QFont,
    QIcon,
    QImage,
    QKeyEvent,
    QTextCharFormat,
    QTextCursor,
    QTextFormat,
    QTextImageFormat,
)
from PySide6.QtWidgets import (
    QApplication,
    QColorDialog,
    QFileDialog,
    QFontDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizeGrip,
    QSizePolicy,
    QSplitter,
    QTextEdit,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..model.message import (
    Direction, Message, MessageKind, PendingOffer, TransferState, is_image_name,
)
from ..model.peer import Peer
from ..protocol.constants import ABSENCE_STATES, parse_feiq_version
from . import emoticons as emo
from . import icons
from . import widgets as ui_widgets
from .message_view import MessageView, receive_all_text
from .message_menu import (
    IMAGE_MENU_ENTRIES as _IMAGE_MENU_ENTRIES,
    TEXT_MENU_ENTRIES as _TEXT_MENU_ENTRIES,
    add_image_to_faces,
    copy_image_bitmap,
    copy_image_file,
    save_image_as,
    show_image_content,
    show_image_menu,
    show_text_menu,
)
from .theme import Palette, content_font
from .transfer_panel import TransferPanel
from .widgets import EmoticonPicker, InitialsAvatar, paths_from_mime
from ..i18n import tr

log = logging.getLogger(__name__)

#: 一次加载的消息条数。
#:
#: 原版是把整个会话一次性读进 RichEdit 的；我们用 QTextDocument 承载，
#: 200 条的量级下渲染与滚动都没有感知，因此默认值取大一些，
#: 正常使用根本碰不到"上翻加载"这条路径。
PAGE_SIZE = 200

#: 打开聊天窗时**回显多少条历史**。``0`` = 一条都不回显，消息区留白。
#:
#: ★ 1.9.6（§2.145）用户明确要求：
#:   `打开对话框或者群窗口，不要显示最后的消息，要显示空白`
#:
#: 所以开窗不再把最近 200 条铺出来。**历史没丢**：工具栏那颗时钟 /
#: 右键「查看完整聊天记录」一直能翻（``HistoryViewer``，走另一条路，
#: 不经过这里）。窗口已经开着时收到的新消息照常追加 —— 用户要看的是
#: "刚来的"，不是"上次聊的"。
#:
#: ⚠️ 勿扰模式下收到的消息**不会再自动出现在窗里**（以前靠开窗回显捞回来）。
#: 消息仍然落库，去「查看完整聊天记录」看。
HISTORY_ON_OPEN = 0

#: 同一条消息里，输入框 / 图标等间距
_GAP = 6


class ChatInput(QTextEdit):
    """聊天输入框。

    ★ 1.5.12 用户明确要求：**Enter 不再发送消息**（原版是 Enter 直接发）。

    发送只有三条路，默认只开前两条：

      * 点右下角「发送(&S)」按钮；
      * 按 **Alt+S**；
      * （用户在 设置 → 发送选项 里主动打开"Enter 直接发送"后）Enter。

    ``send_with_enter`` 默认 False；Enter / Shift+Enter / Ctrl+Enter 都是换行。

    ★ 1.9.31（§2.172）用户：`单聊和群聊都不支持复制粘贴图片发送？`
    —— 以前这里对剪贴板里的**位图**完全没处理：``QTextEdit`` 默认只认文本 /
    URL，浏览器里 Ctrl+C 一张图再 Ctrl+V 什么都进不来。现在重写了
    :meth:`canInsertFromMimeData` / :meth:`insertFromMimeData`，剪贴板里有
    位图或图片文件时**接过来**：落盘成 PNG → 光标处插缩略图 → 发
    :attr:`imagePasted` 让窗口把路径记进待发送队列（点「发送」才真发，
    与截图那条路一致）。**只认图**，纯文本 / 非图片文件仍走基类默认行为。
    """

    sendRequested = Signal()
    typingChanged = Signal(bool)
    #: 从剪贴板粘进来的图：参数是落盘后的 PNG 绝对路径。
    #:
    #: 缩略图由本控件插在**光标处**（粘贴就该落在光标位置，不是文末），
    #: 窗口只负责登记待发送队列 —— 别在窗口里再插一次，会变成两张图。
    imagePasted = Signal(str)
    #: 从剪贴板粘进来的**文件**（非单个图片文件）：参数是本地路径列表。
    #: 2026-12-19 用户：粘贴文件应进「待发送」，不许把文件路径名写进输入框。
    filesPasted = Signal(list)

    #: 输入区缩略图宽度上限（与截图那条路同一个值，§2.36）
    #: ★ 1.9.57（§2.211）：240 → **360**。用户两次反馈"粘进录入区的图被缩小了"——
    #   那是输入框里的**预览**（发出去的仍是原文件），240 宽在高分屏上确实太小。
    THUMB_WIDTH = 360

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        #: True = Enter 也当发送（用户自己开的）；默认 False ⇒ Enter 只换行
        self.send_with_enter = False
        self.setAcceptRichText(False)
        # 原版输入框没有占位提示文字（§2.26 ⑤），别加。
        # §2.62：高度由外层容器分配（原版 71px），这里只给一个很小的下限，
        # 否则 setMinimumHeight(72) 会把 125px 的输入区顶爆。
        self.setMinimumHeight(40)
        self.setFrameShape(QFrame.NoFrame)
        # ★ §2.61：输入的字跟消息正文同号（宋体 12pt）。QSS 那条
        #   `QWidget#inputPanel QTextEdit` 只管控件字体，文档默认字体在这里补。
        self.setFont(content_font())
        self.document().setDefaultFont(content_font())

        self._idle = QTimer(self)
        self._idle.setSingleShot(True)
        self._idle.setInterval(2000)
        self._idle.timeout.connect(lambda: self.typingChanged.emit(False))
        self._typing_sent = False

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        key = event.key()
        mods = event.modifiers()

        # ★ 1.5.12：**Alt+S 发送**。用户要求"必须点发送键或 Alt+S"，
        #   所以这是除了按钮之外唯一的键盘发送口。放在最前面判，
        #   免得 Alt 组合先被输入法/其它分支吃掉。
        if key == Qt.Key_S and (mods & Qt.AltModifier):
            self.sendRequested.emit()
            return

        if key in (Qt.Key_Return, Qt.Key_Enter):
            plain = not (mods & (Qt.ShiftModifier | Qt.ControlModifier | Qt.AltModifier))
            # 只有用户自己把"Enter 直接发送"打开时才发；默认走下面 super() 换行
            if self.send_with_enter and plain:
                self.sendRequested.emit()
                return
            # 换行：Enter / Shift+Enter / Ctrl+Enter 一律落到 QTextEdit 默认行为
            super().keyPressEvent(event)
            return
        super().keyPressEvent(event)

    # -- 剪贴板：粘贴图片（§2.172） --------------------------------------

    @staticmethod
    def clipboard_image(source) -> Optional[QImage]:  # noqa: ANN001
        """从剪贴板数据里取一张可用的位图；没有就返回 ``None``。

        三条来源，顺序有讲究：

          1. ``hasImage()`` —— 浏览器 / 截图工具 / 看图软件拷来的位图（最常见）；
          2. ``hasUrls()`` 里的**第一个图片文件** —— 资源管理器里 Ctrl+C 一个 png；
          3. 其余（纯文本、非图片文件的路径）一律不碰，交给基类默认处理。

        ⚠️ 这里**只读不写盘** —— ``canInsertFromMimeData`` 会为了"能不能粘贴"
        反复调它，落在那里写文件会一按 Ctrl+V 先存一堆没人要的 PNG。
        """
        if source is None:
            return None
        if source.hasImage():
            data = source.imageData()
            image = data if isinstance(data, QImage) else None
            if image is None and data is not None and hasattr(data, "toImage"):
                image = data.toImage()          # 少数平台给的是 QPixmap
            if image is None:
                try:
                    image = QImage(data)
                except (TypeError, ValueError):
                    image = None
            if image is not None and not image.isNull():
                return image
        if source.hasUrls():
            for url in source.urls():
                if not url.isLocalFile():
                    continue
                path = url.toLocalFile()
                if not is_image_name(path) or not os.path.isfile(path):
                    continue
                image = QImage(path)
                if not image.isNull():
                    return image
        return None

    def canInsertFromMimeData(self, source) -> bool:  # noqa: N802
        if self.clipboard_image(source) is not None:
            return True
        if paths_from_mime(source):
            return True
        return super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source) -> None:  # noqa: N802
        """Ctrl+V：位图 / 单个图片文件 → 待发图片；其它文件 → 待发文件；文本照旧。

        用户 1.9.31：粘图片要能发 → 走 ``imagePasted``。
        用户 2026-12-19：剪贴板里是文件时，进「待发送文件队列」——以前落到
        ``QTextEdit`` 基类，把 ``file:///...`` 路径名写进了输入框。
        """
        image = self.clipboard_image(source)
        files = paths_from_mime(source)
        # 单个图片文件仍按"粘贴图片"处理（§2.172 的既有行为：插缩略图）；
        # 多个文件 / 非图片文件 → 待发送文件队列，输入框里不写路径。
        if image is not None and len(files) <= 1:
            self.attach_image(image)
            return
        if files:
            self.filesPasted.emit(files)
            return
        super().insertFromMimeData(source)

    def attach_image(self, image: QImage) -> None:  # noqa: ANN001
        """位图 → 落盘 PNG → 光标处插缩略图 → 通知窗口登记待发送。

        顺序不能反：先落盘再插缩略图，写盘失败就什么都不做（免得输入框里
        出现一张"看着在、发出去是空"的图）。
        """
        if image is None or image.isNull():
            return
        from .screenshot import save_image_to_temp  # 局部导入：避免循环引用

        path = save_image_to_temp(image, prefix="粘贴")
        if not path:
            log.warning(tr("粘贴图片：PNG 写不进临时目录，已忽略这次粘贴"))
            return
        thumb = image
        if thumb.width() > self.THUMB_WIDTH:
            thumb = thumb.scaledToWidth(self.THUMB_WIDTH, Qt.SmoothTransformation)
        cursor = self.textCursor()
        cursor.insertImage(thumb)
        cursor.insertText("\n")
        self.setTextCursor(cursor)
        self.setFocus()
        log.info("粘贴图片：已放进输入区待发送（%d×%d，缩略图 %d 宽）",
                 image.width(), image.height(), thumb.width())
        self.imagePasted.emit(path)

    # ---- 表情：显示位图，存的是报文码 ----------------------------------

    def insert_emoticon(self, token: str) -> None:
        """往光标处插一个表情：**屏幕上是一张位图，正文里存的是报文码**。

        原版输入框就是这个效果 —— RichEdit 里挂一个位图对象，文本流里存的
        仍是 ``/:)``。我们照这个做：``QTextImageFormat`` 的
        ``ImageAltText`` 存码，:meth:`serialize_text` 再还原回来。

        ⚠ 不能只插图不带码：那样发出去的正文里没有 ``/:)``，对端收到的
        就是"一张图片"而不是"一个表情"，等于把表情降级成图片消息。
        """
        cursor = self.textCursor()
        path = emo.face_for_code(token)
        if not path:
            cursor.insertText(token)      # 位图没带上：退回发码，对端照样认
        else:
            fmt = QTextImageFormat()
            fmt.setName(QUrl.fromLocalFile(path).toString())
            fmt.setWidth(emo.FACE_PX)
            fmt.setHeight(emo.FACE_PX)
            fmt.setProperty(QTextFormat.ImageAltText, token)
            cursor.insertImage(fmt)
        self.setTextCursor(cursor)
        self.setFocus()

    def serialize_text(self) -> str:
        """输入框 -> **要发出去的正文**（表情还原成报文码）。

        ``toPlainText()`` 对内嵌图只会给出 U+FFFC，所以必须自己走一遍文档：
        ``ImageAltText`` 以 ``/`` 开头的是表情（还原成码），其余图片是粘贴
        过来的截图缩略图（丢弃 —— 截图本身走 ``_pending_images`` 那条路）。
        """
        parts: list[str] = []
        block = self.document().begin()
        while block.isValid():
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                iterator += 1
                if not fragment.isValid():
                    continue
                char_format = fragment.charFormat()
                if char_format.isImageFormat():
                    alt = char_format.toImageFormat().property(
                        QTextFormat.ImageAltText
                    )
                    if isinstance(alt, str) and alt.startswith("/"):
                        parts.append(alt)
                    continue
                parts.append(fragment.text())
            block = block.next()
            if block.isValid():
                parts.append("\n")
        return "".join(parts)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        super().changeEvent(event)
        # 输入内容变化时通知对方"正在输入"
        if event.type() == QEvent.KeyRelease or event.type() == QEvent.InputMethod:
            if self.toPlainText().strip() and not self._typing_sent:
                self._typing_sent = True
                self.typingChanged.emit(True)
            self._idle.start()

    def notify_stopped(self) -> None:
        if self._typing_sent:
            self._typing_sent = False
            self.typingChanged.emit(False)
            self._idle.stop()


class ChatTitleBar(QFrame):
    """聊天窗的自绘标题栏（§2.16 照虚机原版重做，§2.19 ⑦ 按 1:1 截图标定）。

    实测（``shots/orig-chat11.png``，1:1，宽 513 = 511 客户区 + 左右各 2px 边框）：

      * 标题栏**高 40px**（y2..42）—— 旧值是 28，是从一张**底部被裁过**的
        截图量的，偏小 12px；
      * 左边一颗 **橙色小人**（就是主窗资料区那个位图），实测小人本体
        20×23、中心 y21 ⇒ 在 40px 的栏里正好居中。复刻版把
        :class:`~linx.ui.widgets.InitialsAvatar` 开到 **30px**：那个位图
        42px 里小人占 28px 宽，按比例 30px 时小人正好 20px 宽，同源同形；
      * 「名字(主机名)」—— 深色粗体，**字号与主窗标题一致**（10pt，
        墨迹高 12px，两处实测一样）；
      * 靠右 **4 颗按钮**：``[▼ 收起侧栏] [— 最小化] [□ 最大化] [✕ 关闭]``，
        每颗之间一条分隔线。

    复刻版沿用主窗口 :class:`~linx.ui.main_window.LinxTitleBar` 的对象名
    （``linxTitleBar`` / ``linxTitleText`` / ``titleBtn`` / ``titleSep``），
    这样 QSS 里那一整套薄荷绿渐变样式**直接复用**，不必再写一遍。

    原生标题栏（浅灰渐变 + 系统按钮 + Qt 那个 "?" 上下文帮助按钮）是聊天窗
    "不像飞秋"的头号来源，所以窗口用 ``FramelessWindowHint``，拖动与双击最大化
    只能自己实现。
    """

    #: 原版实测高度（§2.62：y1..39，自绘无系统边框 ⇒ 从 0 起算 39px）
    HEIGHT = 39

    def __init__(self, window: "ChatWindow"):
        super().__init__(window)
        self._win = window
        self._drag_from: Optional[QPoint] = None
        self.setObjectName("linxTitleBar")
        # ★ 聊天窗的标题栏和主窗**不是同一条渐变**（主窗 20px 高、聊天窗 40px，
        #   而且聊天窗这条要和下面的工具条连成**一整块 80px 的连续渐变**）。
        #   对象名仍叫 `linxTitleBar`，这样 `QFrame#linxTitleBar QToolButton`
        #   那一整套后代规则照样命中；只额外挂一个动态属性给 QSS 加"渐变端点"
        #   那条规则用（见 theme.build_qss）。
        self.setProperty("chatWindow", True)
        self.setFixedHeight(self.HEIGHT)
        # ★ 1.10.2（用户 2026-12-10）：标题栏**不要手掌光标**，用默认箭头。
        #   手掌是"可拖拽"的暗示，但用户明确表示看着别扭，且无边框窗口
        #   本来就是拖一下就动，不需要额外提示。

        row = QHBoxLayout(self)
        # 原版：头像框**紧贴客户区左边**（x0..32），标题文字落在 x37；头像框
        # y2..38 —— 所以上下各留 2px，左边不留。
        row.setContentsMargins(0, 2, 3, 0)
        # ★ 间距必须是 0：头像框右边到文字左缘只有 5px，靠 `spacing` 一起管
        #   会把右边那 4 颗按钮也挤在一起。文字那边用 label 自己的左边距补。
        row.setSpacing(0)

        # 单独抠的那张（33×37，框/人比例和主窗资料区那张不同）。
        # 抠不到位图时 :meth:`InitialsAvatar.set` 自动回退到自绘小人。
        self.avatar = InitialsAvatar(window._peer_name(), self.HEIGHT, framed=True,
                                     bitmap_name="chat-avatar")
        row.addWidget(self.avatar, 0, Qt.AlignTop)

        self.title_label = QLabel(window._title())
        self.title_label.setObjectName("linxTitleText")
        # ★ 文字**顶部对齐**，不是垂直居中：原版标题墨迹在 y9..20，而标题栏有
        #   40px —— 墨迹中心 14.5 离栏中心 20 差了 5.5px（主窗那条 20px 的
        #   标题栏里墨迹也在 y8..19，两处**绝对位置一样**，说明飞秋是按固定
        #   顶距画的，不是居中画的）。
        self.title_label.setContentsMargins(4, 5, 0, 0)
        row.addWidget(self.title_label, 0, Qt.AlignTop | Qt.AlignLeft)
        row.addStretch(1)

        self.fold_btn = self._button("win-fold", tr("收起 / 展开右侧栏"), window.toggle_side_panel)
        # ★ 优先用原版位图（§2.26 从用户提供的 1:1 截图抠出）：原版这颗是
        #   「白框 + 白色实心▼」的图钉样子，自绘线稿一眼就能看出不是原版。
        pin = icons.bitmap("title-pin")
        if pin is not None:
            self.fold_btn.setIcon(QIcon(pin))
            self.fold_btn.setIconSize(QSize(pin.width(), pin.height()))
        row.addWidget(self.fold_btn, 0, Qt.AlignVCenter)
        row.addWidget(self._separator(), 0, Qt.AlignVCenter)

        self.min_btn = self._button("win-min", tr("最小化"), window.showMinimized)
        row.addWidget(self.min_btn, 0, Qt.AlignVCenter)
        row.addWidget(self._separator(), 0, Qt.AlignVCenter)

        self.max_btn = self._button("win-max", tr("最大化 / 还原"), self._toggle_max)
        row.addWidget(self.max_btn, 0, Qt.AlignVCenter)
        row.addWidget(self._separator(), 0, Qt.AlignVCenter)

        self.close_btn = self._button("close", tr("关闭"), window.close)
        row.addWidget(self.close_btn, 0, Qt.AlignVCenter)

    # ---- 装配小工具 ----

    def _button(self, icon_name: str, tip: str, slot) -> QToolButton:
        btn = QToolButton()
        btn.setObjectName("titleBtn")
        btn.setAutoRaise(True)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setFixedSize(16, 16)
        btn.setIconSize(QSize(12, 12))
        btn.setToolTip(tip)
        btn.setProperty("iconName", icon_name)
        pal = self._win.palette
        btn.setIcon(icons.icon(icon_name, pal.on_title_c, hover_color=pal.primary))
        btn.clicked.connect(slot)
        return btn

    def _separator(self) -> QFrame:
        sep = QFrame()
        sep.setObjectName("titleSep")
        sep.setFixedSize(1, 14)
        return sep

    def _toggle_max(self) -> None:
        if self._win.isMaximized():
            self._win.showNormal()
        else:
            self._win.showMaximized()
        # ★ 这里**必须**用 self._win.palette：ChatTitleBar 自己是 QWidget，
        #   `self.palette` 解析到的是 QWidget.palette() 这个**内置方法**，
        #   取 .on_title_c 直接 AttributeError（1.5.6 冒烟日志里逮到的：
        #   `'builtin_function_or_method' object has no attribute 'on_title_c'`
        #   —— 双击标题栏最大化就炸，slot 异常在 windowed 版里完全静默）。
        pal = self._win.palette
        self.max_btn.setIcon(
            icons.icon(
                "win-restore" if self._win.isMaximized() else "win-max",
                pal.on_title_c,
                hover_color=pal.primary,
            )
        )

    # ---- 刷新（换肤 / 对端改名时调用） ----

    def refresh(self) -> None:
        self.title_label.setText(self._win._title())  # noqa: SLF001
        # Apple 格局：标题栏是 39px 浅色平底 —— 头像缩到 28px 垂直居中、
        # 左边留 10px；classic 保持原版"头像 39px 贴左上角"的摆位。
        pal = getattr(self._win, "palette", None)
        apple = bool(getattr(pal, "is_apple", False))
        row = self.layout()
        if apple:
            self.avatar.set_size(28)
            if row is not None:
                row.setContentsMargins(10, 0, 8, 0)
                row.setAlignment(self.avatar, Qt.AlignVCenter)
                row.setAlignment(self.title_label, Qt.AlignVCenter | Qt.AlignLeft)
            self.title_label.setContentsMargins(0, 0, 0, 0)
        else:
            self.avatar.set_size(self.HEIGHT)
            if row is not None:
                row.setContentsMargins(0, 2, 3, 0)
                row.setAlignment(self.avatar, Qt.AlignTop)
                row.setAlignment(self.title_label, Qt.AlignTop | Qt.AlignLeft)
            self.title_label.setContentsMargins(4, 5, 0, 0)
        self.avatar.set(self._win._peer_name())  # noqa: SLF001

    # ---- 拖动 / 双击最大化（无边框窗口必须自己实现） ----

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._drag_from = (
                event.globalPosition().toPoint() - self._win.frameGeometry().topLeft()
            )
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_from is not None and event.buttons() & Qt.LeftButton:
            self._win.move(event.globalPosition().toPoint() - self._drag_from)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self._drag_from = None
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        self._toggle_max()
        super().mouseDoubleClickEvent(event)


class ChatWindow(QMainWindow):
    """与某个对端的聊天窗口。"""

    sendText = Signal(str, str)          # peer_ip, text
    sendFiles = Signal(str, list, str)   # peer_ip, [paths], text
    knock = Signal(str)                  # peer_ip
    typing = Signal(str, bool)           # peer_ip, typing
    screenshotRequested = Signal(str)    # peer_ip
    #: 工具条第 3 颗「共享文件」—— 打开共享窗并停在这个人身上（§2.85）。
    #: 原版那颗图标（文件夹）就是"看对方共享的文件"的入口，复刻版 1.6.6 及
    #: 以前把它做成了「发送文件夹」⇒ 用户找不到看**对方**共享的地方。
    shareRequested = Signal(str)         # peer_ip
    #: 右栏「监视」按钮（§2.29）—— 打开独立的「文件传送监视」窗
    monitorRequested = Signal()
    closed = Signal(str)                 # peer_ip

    def __init__(
        self,
        app,
        peer_ip: str,
        *,
        palette: Palette,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.app = app
        self.peer_ip = peer_ip
        self.palette = palette
        self._peer_typing = False
        self._tool_actions: list[tuple[QAction, str]] = []
        self._input_icons: list[tuple[QToolButton, str]] = []

        #: 「另存」时"问哪个目录"的钩子。默认弹系统目录选择框；
        #: 测试把它换成"直接返回某个临时目录"，免得卡在模态框上。
        self.choose_save_directory = self._default_choose_save_directory

        self.setWindowTitle(self._title())
        # ★ §2.62（用户提供完整原版截图，1:1 对照）：原版聊天窗就是
        #   **513 × 494**，而且「关闭(C)/发送(S)」两颗按钮在 y477..488
        #   **完整可见** —— 之前记的"520 高、494 是被裁过的"是错的判断，
        #   那张截图只是窗口没截全。现在整段布局按这张图逐行对齐：
        #
        #     标题栏   0..38   (39px)
        #     工具条  39..82   (43px)
        #     正文    83..493
        #     ├ 消息区 83..368  (286px)
        #     └ 输入区 369..493 (125px)
        #        编辑工具栏 369..398 (30) → 输入框 399..469 (71)
        #        → 底部按钮条 470..493 (24)
        self.resize(513, 494)
        self.setMinimumSize(430, 360)
        self.setAcceptDrops(True)
        # 无边框 + 自绘薄荷绿标题栏 —— 原生标题栏是"不像原版"的头号来源。
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        # ★ §2.67 无边框窗口**没有系统边框**，不自己实现就完全拖不动大小。
        #   事件过滤器装在 QApplication 上：鼠标事件先是发给各个子控件，
        #   QSplitter / 表格 / 输入框都会把 move 事件吃掉，窗口根本收不到。
        self._edge_cursor_state = Qt.Edge(0)
        self._edge_cursor_target = None
        #: 是否正处于"应用级覆盖光标"状态（见 _set_edge_cursor）
        self._edge_override = False
        #: Wayland 拿不到全局光标位置（QCursor.pos() 不可信），
        #: 这台机器上只能走"事件驱动"那条路，定时校正必须关掉。
        self._wayland = self._is_wayland_session()
        QApplication.instance().installEventFilter(self)
        # ★★ 1.10.2 v2：子控件会吃掉 MouseMove、离开事件也不总派发，
        #   所以再加一个轻量定时器持续校正 —— 任何残留最多活 120ms。
        self._edge_timer = QTimer(self)
        self._edge_timer.setInterval(120)
        self._edge_timer.timeout.connect(self._edge_tick)
        if not self._wayland:
            self._edge_timer.start()

        self._build_toolbar()
        self._build_body()
        self._watch_inner_drops()
        self.refresh_peer_info()

        self.load_history(limit=HISTORY_ON_OPEN)
        # ★ 1.9.3（§2.141）：窗口是新造的时候，把引擎里还挂着的邀约还原回来。
        #   以前这份状态只活在窗口控件里 ⇒ 用户关一次聊天窗，待接收清单就没了。
        self._restore_pending_offers()

    # ------------------------------------------------------------------
    # 无边框窗口的边缘拖拽缩放（§2.67）
    # ------------------------------------------------------------------

    #: 边缘热区宽度（px）。太小抓不住，太大挤占内容区的点击。
    #:
    #: ★ 取 6 而不是 4：真鼠标扫过左边缘实测（光标逐像素移动、看有没有 MouseMove
    #: 进来），**最外面 1~2 列完全不派发鼠标事件** —— Windows 把窗口最外那一列
    #: 当非客户区（边框）用掉了，Qt 根本收不到。所以标称 6px 的抓取带里真正能用
    #: 的是里面那 4~5px，再窄就"看着能拖、实际拖不动"。
    _EDGE_GRAB = 6

    def _edges_at(self, pos: QPoint) -> Qt.Edges:
        """客户区坐标 ``pos`` 命中了哪几条边（没命中返回空）。"""
        edges = Qt.Edge(0)
        w, h = self.width(), self.height()
        if pos.x() <= self._EDGE_GRAB:
            edges |= Qt.Edge.LeftEdge
        elif pos.x() >= w - self._EDGE_GRAB - 1:
            edges |= Qt.Edge.RightEdge
        if pos.y() <= self._EDGE_GRAB:
            edges |= Qt.Edge.TopEdge
        elif pos.y() >= h - self._EDGE_GRAB - 1:
            edges |= Qt.Edge.BottomEdge
        return edges

    def _set_edge_cursor(self, edges: Qt.Edges, target=None) -> None:
        """按命中的边切换**应用级覆盖光标**（``QApplication.setOverrideCursor``）。

        ★★ 1.10.2 v2（用户 2026-12-10：「横纵向边缘滑过、拖完释放再进窗口都是
        残留」）：旧实现把光标设在**鼠标下的子控件**上。子控件普遍没开
        ``mouseTracking``，鼠标滑进它内部就不再收到 MouseMove，那次设置从此没
        人清；拖动释放后也不会补一次事件 —— 于是窗口里到处都是双箭头。

        改成应用级覆盖后，光标由 Qt 统一接管、与子控件无关；再配
        :meth:`_edge_tick` 每 120ms 校正，残留最多存活一个节拍。
        """
        shape = None
        if edges == Qt.Edge.LeftEdge or edges == Qt.Edge.RightEdge:
            shape = Qt.SizeHorCursor
        elif edges == Qt.Edge.TopEdge or edges == Qt.Edge.BottomEdge:
            shape = Qt.SizeVerCursor
        elif edges == (Qt.Edge.LeftEdge | Qt.Edge.TopEdge) or edges == (
            Qt.Edge.RightEdge | Qt.Edge.BottomEdge
        ):
            shape = Qt.SizeFDiagCursor
        elif edges:
            shape = Qt.SizeBDiagCursor

        if shape is None:
            if self._edge_override:
                try:
                    QApplication.restoreOverrideCursor()
                finally:
                    self._edge_override = False
            self._edge_cursor_state = Qt.Edge(0)
            return
        if self._edge_cursor_state == edges and self._edge_override:
            return                       # 同一条边，别每帧重设（省得闪）
        self._edge_cursor_state = edges
        if self._edge_override:
            QApplication.changeOverrideCursor(QCursor(shape))
        else:
            QApplication.setOverrideCursor(QCursor(shape))
            self._edge_override = True

    @staticmethod
    def _is_wayland_session() -> bool:
        """是否 Wayland 会话（没有全局光标查询，``QCursor.pos()`` 不可信）。"""
        try:
            return QGuiApplication.platformName().lower().startswith("wayland")
        except Exception:                                    # noqa: BLE001
            return False

    def _edge_tick(self) -> None:
        """定时校正：鼠标在哪、命中哪条边，全部由它兜底（不依赖事件是否派发）。"""
        if self._wayland:
            return                      # Wayland 没有全局坐标，靠事件与 leave/hide 还原
        try:
            if not self.isVisible() or self.isMinimized() or self.isMaximized():
                self._set_edge_cursor(Qt.Edge(0))
                return
            pos = QCursor.pos()
            if not self.frameGeometry().contains(pos):
                self._set_edge_cursor(Qt.Edge(0))
                return
            self._set_edge_cursor(self._edges_at(self.mapFromGlobal(pos)))
        except RuntimeError:
            pass

    def hideEvent(self, event) -> None:  # noqa: N802
        """隐藏前还掉覆盖光标，否则会残留到别的程序上。"""
        try:
            self._set_edge_cursor(Qt.Edge(0))
        except RuntimeError:
            pass
        super().hideEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        """鼠标离开窗口时清掉边缘光标，避免"带出窗口"再回来还留着。"""
        try:
            self._set_edge_cursor(Qt.Edge(0))
        except RuntimeError:
            pass
        super().leaveEvent(event)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        """**唯一**的事件过滤器：无边框拖边（§2.67）+ 内部文件拖放接管。

        ★★ 这个类里**只能有一个** ``eventFilter``。
        1.5.6 之前写了两个（上面拖边一个、文件拖放一个），Python 里**后定义的
        静默覆盖前一个** —— 拖边整段成了死代码，界面表现就是"聊天窗边缘根本
        拖不动大小"，而单测直接调 ``_edges_at()`` 全都过（判据错了一层）。
        排查"某个方法写了却不生效"时，先 grep 方法名在本类里出现几次。
        """
        try:
            etype = event.type()
            if etype in (QEvent.MouseMove, QEvent.MouseButtonPress):
                return self._filter_edge_resize(obj, event, etype)
            if etype in (QEvent.DragEnter, QEvent.DragMove, QEvent.Drop):
                return self._filter_file_drop(obj, event, etype)
        except RuntimeError:
            # 3. 退出阶段控件已经销毁，Qt 还在派事件；不兜住就是满屏
            #    "Internal C++ object already deleted"。
            return False
        return False

    def _filter_edge_resize(self, obj, event, etype) -> bool:
        """鼠标落在本窗口边缘时接管：按下 → 交给系统拖边，移动 → 换光标。

        ★ 护栏与坑：
          1. **不调 ``super().eventFilter()``** —— QObject 的默认实现就是
             ``return False``，绕过去反而躲开 PySide 那条"MRO 里谁的 Python
             override 该接"的歧义（实测会和主窗的 eventFilter 互相串）。
          2. 不可见 / 已最大化时不算边缘（最小化到托盘时不该生效）。
          3. 坐标必须 ``mapFromGlobal`` 到**窗口**坐标系 —— 事件是发给子控件的，
             子控件自己的局部坐标拿来跟窗口尺寸比会永远差一截。
        """
        if not self.isVisible() or self.isMaximized():
            return False
        if not isinstance(obj, QWidget) or obj.window() is not self:
            return False
        local = self.mapFromGlobal(event.globalPosition().toPoint())
        edges = self._edges_at(local)
        if etype == QEvent.MouseButtonPress:
            if edges and event.button() == Qt.LeftButton and self.windowHandle() is not None:
                # 交给**系统**去拖边：光标形状、最小尺寸、贴边分屏全都由
                # Windows 处理，比自己算 resize 稳得多。
                # 拖动期间光标交给系统（Windows 自己会显示双箭头），
                # 我们先把覆盖撤掉，免得两边打架
                self._set_edge_cursor(Qt.Edge(0))
                if self.windowHandle().startSystemResize(edges):
                    return True
            return False
        # 移动：光标要同时设在窗口和**鼠标下的那个子控件**上
        # （消息区是 IBeam、表格是箭头，它们有自己的 cursor，设在窗口上没效果）
        self._set_edge_cursor(edges)
        return False

    def _filter_file_drop(self, obj, event, etype) -> bool:
        """消息区 / 输入框上的文件拖放 → 进待发送队列（不让 Qt 插 file:// 文本）。

        只在 :meth:`_watch_inner_drops` 装过的这几个控件上生效 —— 过滤器装在
        QApplication 上，会收到**所有**窗口的事件，不限定就会把拖到主窗的文件
        也塞进这个聊天窗。
        """
        if obj not in self._drop_widgets():
            return False
        mime = event.mimeData()
        if mime is None or not mime.hasUrls():
            return False
        if etype == QEvent.Drop:
            paths = paths_from_mime(mime)
            if paths:
                event.acceptProposedAction()
                self._send_paths(paths)
            return True
        event.acceptProposedAction()
        return True

    # ------------------------------------------------------------------
    # 身份
    # ------------------------------------------------------------------

    def _peer(self) -> Optional[Peer]:
        return self.app.peer(self.peer_ip)

    def _is_self_chat(self) -> bool:
        """这扇窗是不是「和自己对话」（双击好友列表里的自己打开的那扇，§2.187）。

        本机不是 ``Peer``：``app.peer()`` 拿不到、``is_online()`` 恒 False，
        所以标题 / 资料 / 在线提示这几处都要单独走一条路，否则会显示成
        「172.19.112.1 - 离线」。
        """
        checker = getattr(self.app, "is_self", None)
        if checker is None:
            return False
        try:
            return bool(checker(self.peer_ip))
        except Exception:                                  # noqa: BLE001
            return False

    def _self_host(self) -> str:
        service = getattr(getattr(self.app, "engine", None), "service", None)
        return str(getattr(service, "host_name", "") or "")

    def _peer_name(self) -> str:
        if self._is_self_chat():
            return str(getattr(self.app.settings, "display_name", "") or self.peer_ip)
        peer = self._peer()
        return peer.display_name if peer else self.peer_ip

    def _self_name(self) -> str:
        """自己的显示名，用于消息头（原版显示的就是双方各自的昵称）。

        ★ 1.8.24（§2.113）：走 ``display_name``（用户名→登录名）。以前是
        ``user_name or "我"`` —— 昵称留空时消息头上会莫名其妙出现一个"我"，
        而原版显示的是系统登录名。
        """
        return self.app.settings.display_name

    def _title(self) -> str:
        """原版标题就是「名字(主机名)」，离线时后缀一句提示。"""
        # ★ 1.9.37（§2.187）：和自己对话 —— 名字就是自己，**没有"- 离线"**
        if self._is_self_chat():
            name = str(getattr(self.app.settings, "display_name", "") or self.peer_ip)
            host = self._self_host()
            return f"{name}({host})" if host else name
        peer = self._peer()
        if peer is None:
            return self.peer_ip
        host = f"({peer.host})" if peer.host else ""
        base = f"{peer.display_name}{host}"
        if not self.app.is_online(self.peer_ip):
            return tr('{0} - 离线').format(base)
        state = ABSENCE_STATES.get(peer.absence)
        if state and peer.absence:
            return f"{base} - {state}"
        return base

    def refresh_title(self) -> None:
        self.setWindowTitle(self._title())
        # 无边框窗口没有原生标题栏，标题要自己画到自绘标题栏上
        if hasattr(self, "title_bar"):
            self.title_bar.refresh()
        self._update_presence_hint()
        if hasattr(self, "peer_info"):
            self.refresh_peer_info()

    # ------------------------------------------------------------------
    # 顶部工具条（原版是一排无文字图标）
    # ------------------------------------------------------------------

    def _build_toolbar(self) -> None:
        """快捷工具条。

        ⚠️ **不能用 ``addToolBar()``**：那会把工具条插到 central widget **上面**，
        而 central widget 的第一行就是自绘标题栏 —— 结果标题栏被挤到工具条下面，
        原版是「标题栏 → 工具条 → 正文」。所以这里建好之后由 :meth:`_build_body`
        手动塞进纵向布局，工具条对象本身仍然叫 ``self.toolbar``（测试要用）。
        """
        self.toolbar = QToolBar(tr("聊天工具"))
        self.toolbar.setObjectName("chatToolbar")
        self.toolbar.setMovable(False)
        self.toolbar.setFloatable(False)
        # 原版实测（§2.62 用户 1:1 截图逐行量）：这一条 **43px**（y39..82），
        # 8 颗图标本体 24~30px、按 **36px 等距**摆开（首格中心在客户区 x20）。
        self.toolbar.setIconSize(QSize(30, 30))
        self.toolbar.setToolButtonStyle(Qt.ToolButtonIconOnly)
        self.toolbar.setFixedHeight(43)
        self._populate_toolbar()

        # 工具条右侧的**气泡装饰**（§2.26 从原版截图整块抠下）。原版这排
        # 图标只占左边，右侧是一大片半透明泡泡，之前整个右侧空着，一眼假。
        deco_px = icons.bitmap("toolbar-deco")
        if deco_px is not None:
            from PySide6.QtWidgets import QLabel, QSizePolicy

            spacer = QWidget()
            spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
            # 全局 QSS 会把 QWidget 刷成白底 —— stretch 一拉就是一条白块，
            # 必须显式透明（§2.26 ② 实测踩过）。
            spacer.setStyleSheet("background: transparent;")
            self.toolbar.addWidget(spacer)
            deco = QLabel()
            deco.setPixmap(deco_px)
            # 位图整块 154×42（1:1 抠自原版截图），不能塞进 40×40 的方框里
            # 挤压变形 —— 宽度给足、高度压到工具条的 40（42→40 差 2px 看不出）。
            deco.setFixedSize(deco_px.width(), 40)
            deco.setScaledContents(True)
            deco.setAttribute(Qt.WA_TranslucentBackground, True)
            deco.setStyleSheet("background: transparent;")
            self.toolbar.addWidget(deco)

    def _populate_toolbar(self) -> None:
        """按当前皮肤重建图标（换肤时颜色要跟着换）。

        原版这一排图标本身就带多种颜色（屏幕、麦克风、房子、星星……），
        属于"快捷启动"类入口，和聊天功能无关。复写版把它对应成真正有用的
        功能入口，但保持"无文字、单色描边"的形式。

        ⚠️ **窗口抖动不在这里**：它原先混在这一排里，用户反馈"找不到"。
        原版聊天窗的抖动图标在**输入框上方那一行**（原版那里是一颗醒目的
        彩色闪电/震动图标），所以这里也把抖动挪到 :meth:`_build_edit_bar`
        的那一行，并用**强调色**画，一眼能看到。
        """
        self.toolbar.clear()
        self._tool_actions.clear()

        # 原版这一排是**八颗等距、无分隔线**的彩色小图标（虚机截图实测：
        # 屏幕 / 投影仪 / 麦克风 / 三个文件夹 / 星星 / 房子），本质是"快捷启动"，
        # 和聊天功能无关。复写版把它对应成真正有用的八个入口，但保持
        # "**无文字、等距、不加分隔线**"的形态 —— 之前用 addSeparator 隔成
        # 三组，一行里到处是竖线，反而更像别的软件。
        #
        # ⚠️ **窗口抖动刻意不在这里**：它在输入框上方那一行（原版位置）且用
        # 强调色画。这一排里绝不能出现第二个抖动入口（测试钉住了这一点）。
        entries: list[tuple[str, str, object]] = [
            ("screenshot", tr("截取屏幕并发送"), lambda: self.screenshotRequested.emit(self.peer_ip)),
            ("file", tr("发送文件（先进右下待发送队列，点「发送」才发出）"), self._pick_files),
            # ★ 第 3 颗是**原版那颗文件夹图标**的位置（§2.85）。原版点它是
            #   "看对方共享的文件"，1.6.6 及以前这里做成了「发送文件夹」——
            #   于是用户想访问别人设了密码的共享时**没有任何入口**（投诉原话：
            #   "我没有地方访问对方设了密码的共享文件夹文件"）。
            #   「发送文件夹」并不丢：右下待发送面板有「添加文件夹…」，好友
            #   右键菜单也有「发送文件夹」（peer_tree.py）。
            ("share", tr("共享文件（查看对方共享的文件）"), lambda: self.shareRequested.emit(self.peer_ip)),
            ("smiley", tr("插入表情"), self._pick_emoticon),
            ("face", tr("添加自定义表情图片"), self._import_faces),
            ("clip", tr("复制消息区全部文字"), self._copy_all),
            ("clock", tr("查看完整聊天记录"), self._show_full_history),
            ("eraser", tr("清空当前显示（不删除已保存的记录）"), self.clear_view),
        ]

        # ★ 图标优先用**从原版 1:1 截图抠出来的彩色位图**（§2.19 ⑦）。
        #   原版这 8 颗是"快捷启动"类入口（屏幕 / 投影仪 / 麦克风 / 三个文件夹 /
        #   星标 / 房子），和聊天功能对不上号；复刻版**位置照原版、语义换成我们
        #   真正能做的**，但**形态必须是原版那 8 张彩色图** —— 之前用自绘单色
        #   线稿，即使等距排开也一眼看得出不是原版。
        #   抠不到位图时（资源目录被删 / 打包漏带）自动回退到自绘线稿。
        for index, (name, tip, slot) in enumerate(entries, start=1):
            pixmap = icons.bitmap(f"chat-tb-{index}")
            icon = QIcon(pixmap) if pixmap is not None else self._icon(name)
            action = QAction(icon, "", self)
            action.setToolTip(tip)
            action.triggered.connect(lambda _=False, s=slot: s())
            self.toolbar.addAction(action)
            self._tool_actions.append((action, name))

    def _icon(self, name: str):
        return icons.icon(name, self.palette.on_chat_tool_c, hover_color=self.palette.primary)

    def _knock_icon(self):
        """抖动图标：**用户指定的那张表情图**（§2.178）。

        用户 2026-11-22 给了图：`发送窗口抖动图标换成这个`（紫色渐变圆脸 +
        四周波浪线）。它是全彩图，不能走 ``icon()``（那会把整张图染成单色），
        走 ``user_bitmap()`` 原色加载；资源缺失时退回自绘的强调色闪电，
        不至于变成一颗空白按钮。
        """
        px = icons.user_bitmap("knock")
        if px is not None and not px.isNull():
            return QIcon(px)
        return icons.icon(
            "knock", self.palette.accent, hover_color=self.palette.primary_dark
        )

    # ------------------------------------------------------------------
    # 主体：左消息区 + 右文件区
    # ------------------------------------------------------------------

    def _build_body(self) -> None:
        central = QWidget()
        central.setObjectName("chatBody")
        # 自绘窗口边线要 QSS 画在 QWidget 上，必须显式打开样式背景
        central.setAttribute(Qt.WA_StyledBackground, True)
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 原版自上而下：标题栏(40) → 快捷工具条(40) → 正文（§2.19 ⑦ 实测）
        self.title_bar = ChatTitleBar(self)
        root.addWidget(self.title_bar)
        root.addWidget(self.toolbar)

        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(2)
        # 原版两栏之间**只有一条**分界线（在右栏 x344），splitter 自己那条
        # 2px 灰把手会在 x332 再画一道，多出一条线（§2.62 实测）。
        self.splitter.setStyleSheet("QSplitter::handle{background:transparent;}")

        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(0)

        # ⚠️ 消息区顶部**没有**「点击此处聊天窗口显示最近历史消息记录」链接。
        #   早年从一张截图误判成"原版就有"；2026-10-17 用户把复刻版和原版
        #   聊天窗并排截图对比，原版消息区顶部是**空的**，这行蓝字纯属多余，
        #   删（§2.26）。查完整记录的入口在工具条的时钟图标（原版同位置）。
        self.message_view = MessageView(
            self.palette, self_name=self._self_name()
        )
        # §2.79：消息区自己产生不了记录（它不知道对端 IP），"文件已删除"这种
        # 从链接里触发的提示发信号上来，由本窗口落库。
        self.message_view.notePersistRequested.connect(self._remember_note)
        #: 已经发过"全部接收完成"汇总的批次（``ip|packet_no``）。§2.70：
        #: 传输完成是逐文件回调的，不记的话最后一个文件会被当成"批量结束"反复汇总。
        self._summarized_batches: set[str] = set()
        self.message_view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.message_view.customContextMenuRequested.connect(self._message_menu)
        # ★ §2.73 右键菜单照原版只留 3 项，那句"加载更早的消息"没了 ——
        #   改由**滚到顶自动加载**，翻历史的能力没丢。
        self._loading_more = False
        self.message_view.verticalScrollBar().valueChanged.connect(
            self._maybe_load_more
        )
        # 不再连"双击图片查看/编辑" —— 该功能已按用户要求整套删除
        # ★ §2.67 原版可以**拖动录入区上边缘**改变「消息区 / 录入区」的高度，
        #   所以左边不能是一条死布局，得用竖向 QSplitter。把手 4px 透明：
        #   要有命中区才抓得住，但又不能画出一条线（原版这里本来就看不出来），
        #   这 4px 从消息区里扣（286 → 282）。
        self.vsplit = QSplitter(Qt.Vertical)
        self.vsplit.setChildrenCollapsible(False)
        self.vsplit.setHandleWidth(4)
        self.vsplit.setStyleSheet("QSplitter::handle{background:transparent;}")
        self.vsplit.addWidget(self.message_view)

        # "对方正在输入" / "对方已离线" —— 原版没有这一行，是我们新增的能力。
        # ★ §2.62：原版消息区正好占到输入区顶（y368），**中间没有夹层**。
        #   以前把它当布局里的一行，一显示就把消息区顶上去 20px，整窗往下错位
        #   （用户："提示栏、提示信息的位置也要 1:1"）。改成挂在消息区里的
        #   **浮层**：绝对定位在消息区底部，不参与布局，显隐都不影响任何控件。
        self.presence_hint = QLabel(self.message_view)
        self.presence_hint.setTextFormat(Qt.RichText)
        self.presence_hint.setContentsMargins(10, 1, 10, 1)
        self.presence_hint.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        # 浮在消息文本之上，必须有底色，否则和最后一行字糊在一起
        self.presence_hint.setStyleSheet(
            f"QLabel{{background:{self.palette.panel_bg};"
            f"border:1px solid {self.palette.border};}}"
        )
        self.presence_hint.hide()

        self.vsplit.addWidget(self._build_input_panel())
        self.vsplit.setStretchFactor(0, 1)
        self.vsplit.setStretchFactor(1, 0)
        # 原版 513×494：消息区 286 + 输入区 125。扣掉 4px 把手 ⇒ 282 + 125。
        self.vsplit.setSizes([282, 125])
        left_layout.addWidget(self.vsplit, 1)

        self.splitter.addWidget(left)
        self.side_panel = self._build_side_panel()
        self.splitter.addWidget(self.side_panel)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        # 原版实测（§2.62 逐列扫描 y=250）：客户区 513 宽里
        #   左栏 0..333（334px）、右栏底色 334..343（10px 内边距）、
        #   分隔线 x=344、右栏内容 345..510（166px）、右边框 511..512。
        #   ⇒ splitter 分 334 / 179。
        self.splitter.setSizes([334, 179])

        root.addWidget(self.splitter)

    def _build_peer_info(self) -> QWidget:
        """右栏顶部的「对方资料」块（§2.26 照原版截图重排）。

        原版布局（2026-10-17 用户并排截图实测）：

          * 标题是 ``对方资料(<对端 MAC>)`` —— **不是主机名**！MAC 取自
            对端 Ver 信标（``1_lbt6_0#128#<MAC>#…``）的第 3 段；
          * 标题行右端有一颗**圆形 ▶ 小按钮**，点它收起整个右栏
            （再从标题栏的图钉钮展开）；
          * 五个字段（用户名 / 主 机 / 登录名 / 组 名 / IP地址）；
          * 「对方形象照片」**左对齐**粗体，右侧一个**蓝色实心▼**，
            点它折叠 / 展开照片。
        """
        box = QFrame()
        box.setObjectName("sidePanel")
        layout = QVBoxLayout(box)
        # ★ §2.62 按用户给的原版 1:1 截图（513×494）逐行定位：
        #
        #     右栏内容左边界 x345（分隔线 344，左边距 10px）
        #     标题墨迹      y 88.. 99   （正文顶 83 ⇒ +5）
        #     五行字段      y107..197    **行步进 20px**（107/127/147/167/187）
        #     对方形象照片  y220..230
        #     发送文件行    y369..383（框 365..385）
        #     表头          y390..400
        #
        #   ⚠️ 1.5.1 曾用 addStretch(65) 把标题推到右栏**中间**（照了一张我自己
        #   截的图），用户明确反对（"对方资料要最上方"）。原版标题就在最顶上，
        #   留白在「照片按钮」**下面**，所以这里不加任何前置 stretch。
        layout.setContentsMargins(1, 3, 2, 0)
        layout.setSpacing(0)

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(0)

        self.peer_info_title = QLabel()
        self.peer_info_title.setObjectName("sideTitle")
        # ★ 字体用 setFont 强制宋体 9pt（别写进 QSS）：QSS 里 font-weight:600
        #   会让 Qt 挑一个宽度大 18px 的替代字体，把「对方资料(A1B2C3D4E5F6)」
        #   在右栏里截掉尾巴；宋体 9pt 只有 132px，与原版一致（§2.26 ⑥）。
        _title_font = QFont("SimSun", 9)
        _title_font.setBold(True)
        self.peer_info_title.setFont(_title_font)
        self.peer_info_title.setStyleSheet(f"color:{self.palette.text}")
        title_row.addWidget(self.peer_info_title, 1)

        # 标题行右端的圆形 ▶：收起右栏（与标题栏那颗图钉钮互为开关）
        self.panel_toggle_btn = QToolButton()
        self.panel_toggle_btn.setAutoRaise(True)
        self.panel_toggle_btn.setCursor(Qt.PointingHandCursor)
        self.panel_toggle_btn.setToolTip(tr("收起右侧栏"))
        toggle_px = icons.bitmap("panel-toggle")
        if toggle_px is not None:
            self.panel_toggle_btn.setIcon(QIcon(toggle_px))
            self.panel_toggle_btn.setFixedSize(
                toggle_px.width() + 4, toggle_px.height() + 4
            )
            self.panel_toggle_btn.setIconSize(
                QSize(toggle_px.width(), toggle_px.height())
            )
        else:
            # ★ §2.62：原版这颗就是一个**蓝色实心 ▶**（外面一圈浅色圆底）。
            #   以前用 `icons.icon("chevron-right")` + 16×16 固定尺寸 —— 全局
            #   QSS 的 `QToolButton{padding:4px 8px}` 会把 16px 宽的按钮内部
            #   压成 0，**图标整个不显示**（照片那颗箭头是同一个坑）。
            #   改用字符画 + padding 归零 + 圆底，既看得见又随皮肤变色。
            self.panel_toggle_btn.setText("▶")
            self.panel_toggle_btn.setFixedSize(15, 16)
            self.panel_toggle_btn.setStyleSheet(
                f"QToolButton{{color:{self.palette.primary};font-size:7pt;"
                f"padding:0px;border:1px solid {self.palette.border};"
                f"border-radius:7px;background:{self.palette.panel_bg};}}"
                f"QToolButton:hover{{color:{self.palette.primary_dark};"
                f"border-color:{self.palette.primary};}}"
            )
        self.panel_toggle_btn.clicked.connect(self.toggle_side_panel)
        title_row.addWidget(self.panel_toggle_btn, 0, Qt.AlignTop)
        layout.addLayout(title_row)

        # ★ §2.62：字段**紧跟标题**（原版标题墨迹 88..99、首行字段 107..117，
        #   中间只隔 8px），留白全在下方「对方形象照片」之后。
        self.peer_info_body = QLabel()
        self.peer_info_body.setTextFormat(Qt.RichText)
        self.peer_info_body.setWordWrap(True)
        # 竖向 Maximum：最多只占 sizeHint，不吸收剩余空间。
        self.peer_info_body.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self.peer_info_body.setTextInteractionFlags(
            Qt.TextSelectableByMouse | Qt.LinksAccessibleByMouse
        )
        layout.addWidget(self.peer_info_body)
        # 原版最后一行字段墨迹到「对方形象照片」墨迹空 **23px**（197 → 220）。
        # 实测 QLabel 底带 3px 额外行距 ⇒ 这里给 13，按钮内 padding 2 → 墨迹 220。
        layout.addSpacing(13)

        # ★ §2.62：文字和 ▼ **拆成两个按钮**，别用 `ToolButtonTextBesideIcon`
        #   + `LayoutDirection=RightToLeft` 来"让图标排到文字右边"。那种做法下
        #   QToolButton 的 sizeHint 会算到 115px（实测），文字在 RTL 里靠右
        #   对齐 ⇒ 整行右移约 50px，看着像居中了，与原版（贴左）差很远。
        #   原版：文字 347..473、箭头 485..500，都在最左。
        photo_row = QHBoxLayout()
        photo_row.setContentsMargins(0, 0, 0, 0)
        photo_row.setSpacing(10)

        self.photo_btn = QToolButton()
        self.photo_btn.setAutoRaise(True)
        self.photo_btn.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.photo_btn.setText(tr("对方形象照片"))
        # 原版：文字粗体黑字；padding 压到 2/0 —— 全局 QToolButton 的 4px
        # 会把这一行往下顶 2px。
        self.photo_btn.setStyleSheet(
            f"color:{self.palette.text};font-weight:600;font-size:9pt;"
            "padding:2px 0px;"
        )
        self.photo_btn.setCheckable(True)
        self.photo_btn.toggled.connect(self._toggle_peer_photo)
        photo_row.addWidget(self.photo_btn, 0, Qt.AlignLeft)

        self.photo_arrow = QToolButton()
        self.photo_arrow.setAutoRaise(True)
        self.photo_arrow.setFixedSize(14, 16)
        self.photo_arrow.setCursor(Qt.PointingHandCursor)
        self.photo_arrow.setToolTip(tr("展开 / 收起对方形象照片"))
        # 原版那颗就是一个**蓝色实心▼**（不是细线 chevron）。用字符画最省事：
        # 颜色随皮肤走，展开时换 ▲，也不用再维护一张小位图。
        # ⚠️ 必须把 padding 归零 —— 全局 QSS 的 `QToolButton{padding:4px 8px}`
        # 会把 14px 宽的按钮内部压成 0，图标/文字整个不显示（踩过）。
        self.photo_arrow.setStyleSheet(
            f"QToolButton{{color:{self.palette.primary};font-size:8pt;"
            "padding:0px;border:none;background:transparent;}}"
            f"QToolButton:hover{{color:{self.palette.primary_dark};}}"
        )
        self._set_photo_arrow(False)
        # 点箭头等于点文字（原版两颗都能点）
        self.photo_arrow.clicked.connect(
            lambda: self.photo_btn.setChecked(not self.photo_btn.isChecked())
        )
        photo_row.addWidget(self.photo_arrow, 0, Qt.AlignLeft)
        photo_row.addStretch(1)
        layout.addLayout(photo_row)

        self.peer_photo = InitialsAvatar(self._peer_name(), 96)
        self.peer_photo.hide()
        layout.addWidget(self.peer_photo, 0, Qt.AlignHCenter)
        # 剩下的空白全丢在**最后**（原版 238..365 这一大段就是空的，等照片展开）
        layout.addStretch(1)
        return box

    def _set_photo_arrow(self, expanded: bool) -> None:
        """▼ / ▲（原版只有一个蓝色实心▼，展开后翻转成 ▲）。"""
        self.photo_arrow.setText("▲" if expanded else "▼")

    def _toggle_peer_photo(self, checked: bool) -> None:
        self.peer_photo.setVisible(checked)
        self._set_photo_arrow(checked)

    def _peer_mac(self) -> str:
        """对端 MAC（Ver 信标第 3 段）。原版「对方资料(...)」里显示的就是它。"""
        peer = self._peer()
        if peer is None:
            return ""
        info = parse_feiq_version(peer.version or "")
        return str(info["mac"]) if info else ""

    def refresh_peer_info(self) -> None:
        """按当前对端数据刷新「对方资料」块（上线/改名/签名变化时调用）。"""
        # ★ 1.9.37（§2.187）：和自己对话时这块显示**我的资料**，不是"对方(ip)"
        if self._is_self_chat():
            settings = self.app.settings
            host = self._self_host() or "-"
            self.peer_info_title.setText(tr("我的资料"))
            self.peer_info_body.setText(
                self._peer_info_html(
                    tr('用户名:{0}<br/>主 机:{1}<br/>IP地址:{2}').format(settings.display_name or '-', host, self.peer_ip)
                )
            )
            return
        peer = self._peer()
        name = peer.display_name if peer else self.peer_ip
        if peer is None:
            self.peer_info_title.setText(tr('对方资料({0})').format(self.peer_ip))
            self.peer_info_body.setText(self._peer_info_html(tr('IP地址:{0}').format(self.peer_ip)))
        else:
            host = peer.host or "-"
            login = peer.login_name or "-"
            group = peer.group or tr("我的好友")
            # ★ 标题里是 **MAC**（§2.26 对照原版截图定案），不是主机名。
            #   早先写成了 host，而且长主机名会把标题截成"对方资料(DESKTOP-SG7API"。
            #   MAC 取不到（对端不是飞秋系客户端）时退回主机名。
            title_key = self._peer_mac() or host
            self.peer_info_title.setText(tr('对方资料({0})').format(title_key))
            # 原版把两个字段的字段名用空格撑成等宽（"主 机:""组 名:"）
            self.peer_info_body.setText(
                self._peer_info_html(
                    tr('用户名:{0}<br/>主 机:{1}<br/>登录名:{2}<br/>组 名:{3}<br/>IP地址:{4}').format(peer.name or '-', host, login, group, peer.ip)
                )
            )
        self.peer_photo.set(name)

    @staticmethod
    def _peer_info_html(rows: str) -> str:
        """把五行字段包成一段 —— **行距必须是 20px**（§2.62）。

        原版这五行墨迹 11px、**行步进 20px**（用户给的 513×494 原版截图逐行
        实测 107/127/147/167/187）。Qt 不给 QLabel 设 line-height 的话，
        宋体 9pt 的行距只有 14~16px，五行下来比原版矮 20px，整块明显偏紧。
        Qt 的富文本**认 `line-height`**，所以在这里钉死。

        ⚠️ §2.61 记的 16px 是从一张**我自己截的、DPI 不同**的图量的，已作废。
        """
        return f'<p style="margin:0;line-height:20px;">{rows}</p>'

    def _build_side_panel(self) -> QWidget:
        """右侧栏，自上而下照原版：对方资料 / （要接收的文件，来件才出现）/
        「发送文件监视」。

        「要接收的文件」平时**不占位** —— 原版右栏平时只有对方资料和发送
        监视，收到文件邀约时接收区才出现在右栏顶部。邀约处理完（都收了 /
        都拒了）且没有剩余附件时再收回去。
        """
        panel = QWidget()
        panel.setObjectName("sidePanel")
        # §2.62 原版实测：右栏整块 **179px**（334..512：左边距 10 + 分隔线 1 +
        # 内容 166 + 右框 2）。以前按 172 收，内容只有 161，表格四列挤到裁字。
        panel.setMinimumWidth(179)
        panel.setMaximumWidth(179)
        # §2.62：原版右栏自 x334 起是 **10px 浅色留白**，分隔线在 x344，
        # 内容从 x345 开始。所以横向拆成「10px 条 + 1px 线 + 内容」三段，
        # 而不是把 10px 当布局内边距（那样线会留在 x334，跟原版差 10px）。
        root = QHBoxLayout(panel)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.side_gutter = QFrame()
        self.side_gutter.setObjectName("sideGutter")
        self.side_gutter.setFixedWidth(10)
        root.addWidget(self.side_gutter)

        self.side_sep = QFrame()
        self.side_sep.setObjectName("sideSep")
        self.side_sep.setFixedWidth(1)
        root.addWidget(self.side_sep)

        column = QWidget()
        column.setObjectName("sideColumn")
        outer = QVBoxLayout(column)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        root.addWidget(column, 1)

        # 原版右栏**顶部没有任何折叠按钮** —— 收 / 开右栏的入口是标题栏右边
        # 那颗 ▽（ChatTitleBar.fold_btn）。这里原来多摆了一行 `>` 按钮，
        # 既不是原版的样子，又白占一行高度，删掉。
        self.peer_info = self._build_peer_info()
        outer.addWidget(self.peer_info)

        self.recv_panel = TransferPanel(
            self.app,
            palette=self.palette,
            title=tr("要接收的文件"),
            peer_ip=self.peer_ip,
            direction=Direction.IN,
            compact=True,
        )
        self.recv_panel.hide()

        self.send_panel = TransferPanel(
            self.app,
            palette=self.palette,
            # §2.29：「发送文件」是 label，「监视」是按钮 —— 标题只写
            # 「发送文件」，监视入口在面板自己发的 monitorRequested 信号里。
            title=tr("发送文件"),
            peer_ip=self.peer_ip,
            direction=Direction.OUT,
            compact=True,
        )
        self._wire_file_panels()
        # ★ §2.66 垂直分配按原版**最大化**截图反推出来的比例：**3 : 2**。
        #   原版 494 高：接收 247 / (对方资料 36 + 发送 129) = 247 : 165 ≈ 3:2；
        #   原版最大化（右栏可用 590）：接收 357 / 发送 233 = 3:2。
        #   所以接收区吃 3 份、(对方资料 + 发送区) 合计吃 2 份 —— 对方资料
        #   来件时整块消失，那 2 份就全归发送区。以前发送区写死 129，最大化
        #   后它不跟着长，右栏下方留一大片白，跟原版差得最明显。
        self.peer_info.setMinimumHeight(155)
        self.send_panel.setMinimumHeight(129)
        self.send_panel.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Expanding)
        outer.addWidget(self.peer_info, 1)
        outer.addWidget(self.recv_panel)
        outer.addWidget(self.send_panel)
        # 「要接收的文件」出现时，右栏剩余高度要**让给它**（原版就是这样：
        # 对方资料整块消失、接收区吃中间、发送区钉在底部并按 2 份拉伸）。
        self._side_column_layout = outer
        return panel

    def _rebalance_side_panel(self) -> None:
        """按「要接收的文件」是否可见，重新分配右栏竖向 stretch（§2.62/§2.66）。"""
        lay = getattr(self, "_side_column_layout", None)
        if lay is None or not hasattr(self, "recv_panel"):
            return
        # 用 isHidden() 而不是 isVisible()：邀约可能**在窗口 show() 之前**就挂进来
        # （预览脚本、后台收件都是），那时 isVisible() 恒为 False，折叠会白跑一趟。
        # isHidden() 只看"有没有被显式 hide"，与祖先可不可见无关。
        recv_on = not self.recv_panel.isHidden()
        if recv_on:
            # ★ §2.66 原版最大化截图**重新量了一遍**（旧结论 3:2 是量错边界得出
            #   的，作废）：接收区与发送区之间那条绿色横线在 y511，发送区标题行
            #   y512..531、表头 y532 起、窗口底 y727 —— 所以
            #     接收 = 74..510 = 437，发送 = 512..726 = 215，**≈ 2 : 1**。
            #   旧数据把边界取成 y493（那是滚动条**开始**的位置，不是结束），
            #   于是算成 386:258 = 3:2，发送区凭空高了 40px。
            #   两块都必须**跟着窗口长**：写死发送区 129 的话，最大化后它不肯长高，
            #   右栏下方留一大片白 —— 用户说"右边差异太大"就是它。
            lay.setStretch(0, 0)
            lay.setStretch(1, 2)
            lay.setStretch(2, 1)
        else:
            # 平时：对方资料吃掉剩余高度，接收区不占位
            lay.setStretch(0, 1)
            lay.setStretch(1, 0)
            lay.setStretch(2, 0)
        # 收件时把「对方资料」**整块藏起来**（原版最大化截图里，右栏顶部从
        # 工具条下沿直接就接「要接收的文件」，连头像都没有），腾出来的高度
        # 按 3:2 分给接收区和发送区。
        self._fold_peer_info(recv_on)

    def _fold_peer_info(self, fold: bool) -> None:
        """来件时把「对方资料」整块藏掉 / 平时展开五字段（§2.63/§2.66）。

        依据：用户给的**原版「收到文件」截图**里，右栏顶部从工具条下沿直接就是
        「要接收的文件」，**没有**头像，也没有用户名 / 主 机 / 登录名 / 组 名 /
        IP地址 那五行。同一套界面的非收件状态截图（§2.62）里这些是有的 ⇒
        原版来件时整块收起来了。1.5.3 只折成 36px 一条（还留着个 ▸），
        1.5.5 之后照原版**整块隐藏**，高度 0。
        """
        self.peer_info.setVisible(not fold)
        if not fold:
            # 展开时恢复五字段与头像（折叠期间它们被一起藏了）
            for widget in (self.peer_info_body, self.photo_btn, self.photo_arrow):
                widget.setVisible(True)
            self.peer_photo.setVisible(self.photo_btn.isChecked())

    def _wire_file_panels(self) -> None:
        """把右侧两块的按钮接到聊天窗的动作上。

        原版「要接收的文件」有 5 颗按钮（接收 / 全部接收 / 另存 / 全部另存 /
        拒收），「发送文件监视」是待发队列的增删入口 —— 都在
        :mod:`linx.ui.transfer_panel` 里，面板只发信号，动作在窗口这边做
        （因为只有窗口知道"另存"该弹哪个目录对话框、发给谁）。
        """
        self.recv_panel.acceptRequested.connect(self._accept_offers)
        self.recv_panel.saveAsRequested.connect(self._save_offers_as)
        self.recv_panel.rejectRequested.connect(self._reject_offers)

        self.send_panel.addFilesRequested.connect(self._pick_files)
        self.send_panel.addFolderRequested.connect(self._pick_folder)
        self.send_panel.removePendingRequested.connect(self.send_panel.remove_pending)
        self.send_panel.clearPendingRequested.connect(self.send_panel.clear_pending)
        # §2.29：「监视」按钮 → 打开独立的「文件传送监视」窗（实例在主窗口上，
        # 弹窗本身只发信号，由主窗口复用同一个对话框）。
        self.send_panel.monitorRequested.connect(self.monitorRequested.emit)
        # §2.49：面板完整形态里那颗「应用限速值」以前**没人接信号** ——
        # 输完点它什么也不会发生（用户报"限速录入框没法录入"的另一条路径）。
        for panel in (self.recv_panel, self.send_panel):
            panel.speedLimitApplied.connect(self._apply_speed_limit)

    def _apply_speed_limit(self, limit: int) -> None:
        """面板里的「应用限速值」→ 引擎（§2.49）。"""
        self.app.set_send_speed_limit(int(limit))

    def toggle_side_panel(self) -> None:
        """收 / 开右侧栏。入口是标题栏右边那颗 ▽（原版同位置）。"""
        self.side_panel.setVisible(not self.side_panel.isVisible())

    def _show_side_panel(self) -> None:
        """确保右侧栏**可见**（不改折叠状态）。

        拖文件进来、收到文件邀约时都要保证右栏露出来，否则用户会以为
        "拖了没反应 / 没收到"。原版这两个场景也是自动把右栏顶出来的。
        """
        if not self.side_panel.isVisible():
            self.side_panel.setVisible(True)

    # ------------------------------------------------------------------
    # 底部输入区
    # ------------------------------------------------------------------

    def _build_input_panel(self) -> QWidget:
        """输入区：编辑工具栏 → 输入框 → 底部按钮条（原版的三段结构）。

        ★ §2.62 按用户给的原版 1:1 截图逐行定位（513×494）：

          * 编辑工具栏 ``A 😊 🖼▾ …`` 在 **输入框上面**，y369..398（30px）
          * 输入框（纯白）y399..469（71px）
          * 底部「关闭(C) 发送(S)▾」条 y470..493（24px）

        1.5.0/1.5.1 曾把工具条挪到输入框**下面**，用户明确反对（"表情，字体，
        抖动都跑聊天输入框下面？"），这里改回来。

        三段**贴边铺满**，各自铺自己的底色（原版就是这样：输入区浅薄荷、
        底部按钮条薄荷绿），所以外层布局边距为 0，缩进由各段自己出。
        """
        container = QWidget()
        container.setObjectName("inputPanel")
        root = QVBoxLayout(container)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        #: 「待发送图片」——截图完成后放进输入区，点「发送」才真的发（§2.36）。
        #: 原版就是这个行为：双击完成截图 → 图片出现在输入区 → 点发送。
        self._pending_images: list[str] = []

        # ① 编辑工具栏（在输入框**上面**，§2.62 用户点名纠正）
        edit_bar = self._build_edit_bar()
        # 工具条一格 22px，上下各留 4 ⇒ 30px，与原版 y369..398 一致。
        edit_bar.setContentsMargins(5, 4, 5, 4)
        root.addLayout(edit_bar)

        # ② 输入框 —— 吃掉剩下的 71px
        self.input = ChatInput()
        self.input.sendRequested.connect(self._on_send)
        self.input.typingChanged.connect(lambda t: self.typing.emit(self.peer_ip, t))
        # ★ 1.9.31（§2.172）：剪贴板粘进来的图 —— 缩略图输入框自己插好了，
        #   这里只登记路径（再插一次会变成两张图）。
        self.input.imagePasted.connect(self._on_image_pasted)
        self.input.filesPasted.connect(self._on_files_pasted)
        self.input.setContentsMargins(0, 0, 0, 0)
        root.addWidget(self.input, 1)

        # ★ §2.67：录入区上边缘可以拖动（原版实测），所以这里**不能写死**
        #   ``setFixedHeight`` —— 高度被钉死的话外层竖向 splitter 拖不动它。
        #   默认高度仍由 ``_build_body`` 的 ``setSizes([282, 125])`` 给出；
        #   下限留 74（编辑条 30 + 输入框 20 + 底条 24），再矮就没法打字了。
        container.setMinimumHeight(74)

        # ③ 底部按钮条单独一块，才好铺原版那条薄荷绿底色（24px）
        self.foot = QFrame()
        self.foot.setObjectName("chatFoot")
        self.foot.setFixedHeight(24)
        foot_layout = QHBoxLayout(self.foot)
        foot_layout.setContentsMargins(6, 2, 0, 2)
        foot_layout.setSpacing(0)
        foot_layout.addLayout(self._build_button_bar())
        root.addWidget(self.foot)

        self.sync_from_settings()
        return container

    def _build_edit_bar(self) -> QHBoxLayout:
        """输入框上方那一行编辑工具栏（§2.26 照用户并排截图逐颗对齐）。

        原版一行 9 颗**彩色位图**，从左到右依次是：

          ``A`` ``😊`` ``🖼▾截图`` ``照片`` ``✏️画笔`` ``⏱+红`` ``📋剪贴板``
          ``123▾`` ``🧩拼图`` ………（中间留空）……… ``🔓 锁``

        复写版用**从用户 1:1 截图抠出来的原版位图**（``chat-input-1..7``），
        位置、顺序、形态与原版一一对应：

          * ``A``＝字体、``😊``＝表情、``🖼▾``＝截图、``照片``＝**发送图片**、
            ``✏️``＝文字颜色、``⏱``＝完整聊天记录、``📋``＝复制全部；
          * 原版的 ``123▾``（字号下拉）与 ``🧩``（插件）没有对应能力，不放；
          * 抖动是**新增能力**（用户反馈过"找不到"），用**强调色红闪电**
            排在这一行末尾（原版的第 8 颗位置附近），测试钉住了它；
          * 最右那颗**锁**＝回车发送开关，开启态用原版位图 ``chat-lock-open``。
        """
        bar = QHBoxLayout()
        bar.setSpacing(2)

        def _add(icon_name: str, tip: str, slot, *, attr: str | None = None,
                 track: bool = True, bitmap: str | None = None):
            btn = QToolButton()
            btn.setObjectName("editIcon")
            btn.setAutoRaise(True)
            pixmap = icons.bitmap(bitmap) if bitmap else None
            if pixmap is not None:
                # ★ 位图优先且不缩放（§2.19 ⑦）：按钮宽度跟着位图走 ——
                #   位图是 1:1 抠出来的墨迹，宽窄本来就不同（A 窄、截图▾宽）。
                btn.setIcon(QIcon(pixmap))
                btn.setIconSize(QSize(pixmap.width(), pixmap.height()))
                btn.setFixedSize(pixmap.width() + 8, 22)
                track = False   # 位图不上色，换肤时不必重画
            else:
                btn.setFixedSize(22, 22)
                btn.setIconSize(QSize(17, 17))
            btn.setToolTip(tip)
            btn.clicked.connect(slot)
            if attr:
                setattr(self, attr, btn)
            if track:
                self._input_icons.append((btn, icon_name))
            bar.addWidget(btn)
            return btn

        _add("font", tr("设置正文字体与字号"), self._pick_font,
             attr="font_btn", bitmap="chat-input-1")
        _add("smiley", tr("插入表情"), self._pick_emoticon, bitmap="chat-input-2")
        # ★ 1.9.32（§2.175）用户两条：
        #   ① `现有的各种聊天窗的截图图标能换成一把剪刀吗？`
        #   ② `这个选项不是在原截图图标上分出一部分实现的，是单独的一个下拉箭头。`
        #   所以：图标换成**剪刀**（自绘矢量，和其它图标一样随皮肤重着色），
        #   下拉菜单用**单独一颗 12px 的小 ▾**，不再用 ``MenuButtonPopup`` 把
        #   图标那块切走 8~11px（切出来的箭头又小又贴边，跟原版"图标 + ▾"
        #   两颗独立按钮的形态不一样）。
        self._shot_menu = ui_widgets.build_screenshot_menu(
            self, self._screenshot_hide_window(), self._set_screenshot_hide
        )
        self.shot_btn = _add("scissors", tr("截取屏幕（截完放进输入区待发送）"),
                             self._pick_screenshot)
        # ``_add`` 已经把它塞进 bar 了，这里挪进"图标 + 箭头"那个小盒子里
        bar.removeWidget(self.shot_btn)
        shot_box = QWidget()
        shot_box.setObjectName("shotBox")
        # 平铺 QWidget 不吃 QSS 背景时会被刷成白底（§2.26 ②），显式透明
        shot_box.setStyleSheet("background: transparent;")
        shot_row = QHBoxLayout(shot_box)
        shot_row.setContentsMargins(0, 0, 0, 0)
        shot_row.setSpacing(0)
        shot_row.addWidget(self.shot_btn)

        self.shot_arrow = QToolButton()
        self.shot_arrow.setObjectName("editIconArrow")
        self.shot_arrow.setAutoRaise(True)
        # ★ 1.9.37（§2.183）：再窄一半 —— 用户 `这个下三角按钮能不能窄一半的
        #   宽度？`。18→10（图标 14→10）。⚠️ QSS 那条 `#editIconArrow` 的
        #   1px 透明边框会吃掉 2px 内容区（10px 的按钮只剩 8px，图标被裁），
        #   已同步改成 ``border: none``（只留 hover 底色）。
        self.shot_arrow.setFixedSize(10, 22)
        self.shot_arrow.setIconSize(QSize(10, 10))
        self.shot_arrow.setToolTip(tr("截图选项：截图时隐藏 / 显示当前窗口"))
        # ★★ 1.9.33（§2.177）**不挂** ``setMenu`` + ``InstantPopup``：
        #   Qt 会把按钮当 ToolButtonHasMenu，在右下角再画一枚系统小三角，而且
        #   要占内容区 —— 实测 18×22 里 14px 的自绘 ▾ 被压成 ~9px，底下多一块
        #   碎片。用户原话「剪刀出来了，小箭头呢？」就是这个。改成点一下手动弹。
        self.shot_arrow.clicked.connect(self._popup_shot_menu)
        # 换肤时这颗也要跟着重画（和别的编辑条图标同一条路）
        self._input_icons.append((self.shot_arrow, "caret-down"))
        shot_row.addWidget(self.shot_arrow)
        bar.addWidget(shot_box)
        # ★ 1.9.32（§2.174）用户：`复刻版没有发送图片按钮，现在的按钮点下去是
        #   添加自定义表情图片。` 这颗位图（``chat-input-4``，原版那枚"照片"）
        #   以前接的是 :meth:`_import_faces` —— 点开是"选图入库当表情"，
        #   跟"把这张图发给对方"是两件事。现在接发送图片，与截图 / 粘贴同一条路
        #   （只放进输入区待发送）。「添加自定义表情」没丢：右键菜单里有，
        #   表情选择器里的「表情管理…」也能导入。
        _add("image", tr("发送图片（选好后放进输入区，点「发送」发出去）"),
             self._pick_image, attr="image_btn", bitmap="chat-input-4")
        # 画笔 = 文字颜色。图标本身要反映当前选中的颜色，所以单独刷新、不进通用表。
        self._text_color = QColor(self.palette.text)
        self.color_btn = _add("pen", tr("设置文字颜色"), self._pick_color,
                              track=False, bitmap="chat-input-5")
        _add("clock", tr("查看完整聊天记录"), self._show_full_history,
             bitmap="chat-input-6")
        _add("clip", tr("复制消息区全部文字"), self._copy_all, bitmap="chat-input-7")

        # 窗口抖动：强调色 + 醒目位置（用户明确反馈过"找不到"）
        self.knock_btn = QToolButton()
        self.knock_btn.setObjectName("editIcon")
        self.knock_btn.setAutoRaise(True)
        self.knock_btn.setFixedSize(22, 22)
        # 22px 按钮里给到 20px：这张表情图本身内容密（脸 + 一圈波浪线），
        # 17px 会糊成一团浅紫，20px 还能看出眼睛和嘴。
        self.knock_btn.setIconSize(QSize(20, 20))
        self.knock_action = QAction(self._knock_icon(), tr("窗口抖动"), self)
        self.knock_action.setToolTip(tr("发送窗口抖动（抖一下对方的聊天窗口）"))
        self.knock_action.triggered.connect(lambda: self.knock.emit(self.peer_ip))
        self.knock_btn.setDefaultAction(self.knock_action)
        self.knock_btn.setToolTip(tr("发送窗口抖动（抖一下对方的聊天窗口）"))
        bar.addWidget(self.knock_btn)

        bar.addStretch(1)

        # 最右那颗锁：回车发送开关（原版同位置：开锁形态）
        self.lock_btn = QToolButton()
        self.lock_btn.setObjectName("editIcon")
        self.lock_btn.setAutoRaise(True)
        lock_px = icons.bitmap("chat-lock-open")
        if lock_px is not None:
            self.lock_btn.setFixedSize(lock_px.width() + 8, 26)
            self._lock_bitmap = lock_px
        else:
            self.lock_btn.setFixedSize(22, 22)
            self._lock_bitmap = None
        self.lock_btn.clicked.connect(self._toggle_send_with_enter)
        bar.addWidget(self.lock_btn)

        self._refresh_input_icons()
        return bar

    def _toggle_send_with_enter(self) -> None:
        """最右那颗锁：切换「Enter 直接发送」。

        **默认是关的**（1.5.12 起用户要求回车只换行）：关＝Enter 换行，发送请点
        「发送」按钮或按 **Alt+S**；开＝恢复原版那种 Enter 直接发（Shift+Enter 换行）。
        """
        s = self.app.settings
        self.app.update_settings(send_with_enter=not bool(s.send_with_enter))
        self.sync_from_settings()

    def _refresh_lock_button(self) -> None:
        if not hasattr(self, "lock_btn"):
            return
        if self.app.settings.send_with_enter:
            # 开启态＝开锁：优先用原版位图（§2.26 ⑨ 抠自用户截图）
            if getattr(self, "_lock_bitmap", None) is not None:
                self.lock_btn.setIcon(QIcon(self._lock_bitmap))
                self.lock_btn.setIconSize(
                    QSize(self._lock_bitmap.width(), self._lock_bitmap.height())
                )
            else:
                self.lock_btn.setIcon(
                    icons.icon("unlock", "#2e9e4f", hover_color="#1f7a3a")
                )
            tip = tr("回车发送：已开启（Enter 直接发送，Shift+Enter 换行）。点击改为：Enter 只换行，用「发送」按钮或 Alt+S")
        else:
            self.lock_btn.setIcon(
                icons.icon("lock", "#c0392b", hover_color="#8e2a20")
            )
            tip = tr("回车发送：已关闭（Enter 只换行；发送请点「发送」按钮或按 Alt+S）。点击改为 Enter 直接发送")
        self.lock_btn.setToolTip(tip)

    def _build_button_bar(self) -> QHBoxLayout:
        """右下角两颗按钮 —— 原版就是「关闭(C)」「发送(S) ▾」。

        发送按钮是**带下拉的 split button**：主体点击发送，右侧小箭头
        展开"发送后关闭"勾选（等价于编辑栏上那个复选框，原版把常用开关
        都收在按钮下拉里）。
        """
        bar = QHBoxLayout()
        # §2.62 原版实测：关闭框 x204..253（50px）、发送框 x264..331（68px），
        # 两颗之间 **11px**，发送按钮右边缘紧贴左栏右边界（只差 1px）。
        bar.setSpacing(11)
        bar.addStretch(1)

        self.close_btn = QPushButton(tr("关闭(&C)"))
        # 原版这两颗都是**系统浅灰按钮**，没有主色高亮，所以不复用 #primary
        # （主色发送按钮是现代 IM 的观感，原版不是这样）。
        self.close_btn.setObjectName("chatAction")
        self.close_btn.setMinimumWidth(50)   # §2.62 原版实测 50px
        self.close_btn.setToolTip(tr("关闭聊天窗口"))
        self.close_btn.clicked.connect(self.close)
        bar.addWidget(self.close_btn)

        # 原版的「发送(S)」是**带下拉的 split button**（右边一枚小箭头，
        # 展开"发送后关闭"）。QToolButton 才有 MenuButtonPopup，
        # QPushButton 没有 —— 主色样式走 QSS 的 ``QToolButton#primary``。
        self.send_btn = QToolButton()
        self.send_btn.setObjectName("chatAction")
        self.send_btn.setText(tr("发送(&S)"))
        self.send_btn.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.send_btn.setMinimumWidth(68)    # §2.62 原版实测 68px，含下拉箭头
        self.send_btn.setPopupMode(QToolButton.MenuButtonPopup)
        self.send_menu = QMenu(self.send_btn)
        self.send_close_action = self.send_menu.addAction(tr("发送后关闭"))
        self.send_close_action.setCheckable(True)
        self.send_close_action.toggled.connect(self._on_send_close_toggled)
        # 原版 V2.1 的新增功能就挂在这里："转发消息(发送按钮旁边的箭头菜单里)"，
        # 菜单项文案取自原版字符串（`转发最近接收到的消息`）。
        self.send_menu.addSeparator()
        self.forward_action = self.send_menu.addAction(tr("转发最近接收到的消息"))
        self.forward_action.setToolTip(tr("把最近收到的一条消息（含文件）原样转发给对方"))
        self.forward_action.triggered.connect(self._forward_recent)
        self.send_btn.setMenu(self.send_menu)
        self.send_btn.clicked.connect(self._on_send)
        bar.addWidget(self.send_btn)

        # 「发送后关闭」原版**只在发送按钮的下拉里**（那一行编辑工具栏上没有），
        # 所以编辑栏里不再放复选框。旧调用点（``_on_send`` / ``sync_from_settings``）
        # 仍然按 ``close_after_box`` 读写 —— 这里把它别名到同一个 QAction，
        # 行为完全一致，省得再改三处调用。
        self.close_after_box = self.send_close_action

        # 无边框窗口没有系统边框 ⇒ 不给抓手就永远改不了大小。
        # 原版右下角本来就有一条很窄的边框，这个 12px 的抓手位置一致。
        self.size_grip = QSizeGrip(self)
        self.size_grip.setFixedSize(12, 12)
        bar.addWidget(self.size_grip, 0, Qt.AlignBottom | Qt.AlignRight)

        return bar

    def _on_send_close_toggled(self, checked: bool) -> None:
        self.app.settings.close_after_send = checked

    def _refresh_input_icons(self) -> None:
        for btn, name in self._input_icons:
            btn.setIcon(self._icon(name))
        # 下面三颗都不走 _input_icons 那条通用路径，各自的颜色含义不同：
        self._refresh_color_button()   # 画笔要体现"当前选中的文字颜色"
        self._refresh_lock_button()    # 锁要体现开 / 闭
        if hasattr(self, "knock_action"):   # 抖动是强调色
            self.knock_action.setIcon(self._knock_icon())

    def sync_from_settings(self) -> None:
        """从配置同步发送行为。"""
        s = self.app.settings
        self.input.send_with_enter = bool(s.send_with_enter)
        # 原版输入行没有"Enter 发送"这类文字提示（§2.26 ⑤），说明全在锁的
        # tooltip 里 —— 之前放过一个 QLabel，QLabel 不换行时最小宽度=整行，
        # 会把 QSplitter 右栏压到下限（主窗"最小宽度被顶到 588px"的同类坑）。
        self.send_btn.setToolTip(
            tr("发送（Enter / Alt+S）") if s.send_with_enter else tr("发送（Alt+S）")
        )
        if hasattr(self, "send_close_action"):
            self.send_close_action.setChecked(bool(s.close_after_send))
        self._refresh_lock_button()

    # ---- 文字格式 ----

    def _pick_font(self) -> None:
        """原版那个 "A" 按钮：弹字体对话框，字体与字号一起改。"""
        font, ok = QFontDialog.getFont(self.input.currentFont(), self, tr("选择字体"))
        if not ok:
            return
        fmt = QTextCharFormat()
        fmt.setFontFamily(font.family())
        if font.pointSizeF() > 0:
            fmt.setFontPointSize(font.pointSizeF())
        self._merge_format(fmt)

    def _pick_color(self) -> None:
        color = QColorDialog.getColor(self._text_color, self, tr("选择文字颜色"))
        if color.isValid():
            self._text_color = color
            self._refresh_color_button()
            fmt = QTextCharFormat()
            fmt.setForeground(color)
            self._merge_format(fmt)

    def _refresh_color_button(self) -> None:
        if icons.bitmap("chat-input-5") is None:
            # 有原版位图时不上色（位图是用户的固定资产，不能被重画掉）
            self.color_btn.setIcon(
                icons.icon("pen", self._text_color.name(), size=17)
            )
        self.color_btn.setToolTip(tr('文字颜色 {0}').format(self._text_color.name()))

    def _merge_format(self, fmt: QTextCharFormat) -> None:
        cursor = self.input.textCursor()
        if not cursor.hasSelection():
            self.input.mergeCurrentCharFormat(fmt)
            return
        cursor.mergeCharFormat(fmt)
        self.input.mergeCurrentCharFormat(fmt)

    # ---- 表情 ----

    def _pick_emoticon(self) -> None:
        picker = EmoticonPicker(self)
        picker.picked.connect(self._insert_token)
        picker.facePicked.connect(self._send_face)
        pos = self.mapToGlobal(self.rect().topLeft())
        picker.move(pos.x() + 40, pos.y() + 90)
        picker.show()

    def _insert_token(self, token: str) -> None:
        # ★ 1.9.42：插的是**位图**（正文里存报文码），不是那串 ASCII
        #   —— 原版输入框也是这么显示的（§2.192）。
        self.input.insert_emoticon(token)

    def _send_face(self, path: str) -> None:
        """图片表情：走**内嵌图片**那条路，不是文件。

        原版的表情就是 GIF/PNG 位图，所以它和截图是同一类消息
        （单图片附件 + 无正文 ⇒ :class:`MessageKind.IMAGE`，收端自动接收、
        直接在聊天框里画出来，不进接收队列）。
        """
        try:
            self.app.send_image(self.peer_ip, path)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, tr("发送表情"), tr('发送表情失败：{0}').format(exc))

    def _import_faces(self) -> None:
        """把选中的图加进**默认表情组**（右键菜单 / 主窗菜单里的入口，§2.174）。

        ⚠️ 这颗**不再是编辑条上那颗「照片」按钮**了：那颗改成「发送图片」——
        用户 1.9.32 明确要求（`现在的按钮点下去是添加自定义表情图片`）。
        这里保留，是因为"把图存成表情"本身还有用，右键菜单与表情选择器
        「表情管理…」都还能进。
        """
        paths, _ = QFileDialog.getOpenFileNames(
            self, tr("选择要添加的表情图片"), "",
            "图片 (*.gif *.png *.jpg *.jpeg *.bmp *.webp)",
        )
        if not paths:
            return
        # 加进**默认表情组**（并复制到 CustomFace 目录），不再只复制不登记
        added, failed = emo.store().add_faces(paths, 0)
        message = tr('已添加 {0} 个表情。').format(added)
        if failed:
            message += tr(' {0} 个失败!').format(failed)
        QMessageBox.information(self, tr("自定义表情"), message)

    def _pick_image(self) -> None:
        """「发送图片」：选图 → 放进输入区**等发送**（§2.174）。

        与截图（§2.36）和 Ctrl+V 粘贴（§2.172）**同一条路**：

        * 只登记 ``_pending_images`` + 在输入区显示缩略图，**不立刻发**；
        * 点「发送(S)」才按内嵌图（``SENDIMAGE 0xC0`` 分块 JPEG）发出去，
          发之前用户还能配一句话；
        * 多选支持多张，顺序按选择顺序。

        为什么不直接发：原版截图那条路也是"先看得见再发"，用户 1.9.11 明确
        要求过；突然点一下就把图发出去，点错一次就收不回来。
        """
        paths, _ = QFileDialog.getOpenFileNames(
            self, tr("选择要发送的图片"), "",
            "图片 (*.png *.jpg *.jpeg *.gif *.bmp *.webp);;所有文件 (*.*)",
        )
        if not paths:
            return
        for path in paths:
            self.add_pending_image(path)

    # ------------------------------------------------------------------
    # 截图（§2.151）：隐藏 / 显示当前窗口 + 截完放回输入区
    # ------------------------------------------------------------------

    def _screenshot_hide_window(self) -> bool:
        """当前配置：截图时要不要先藏窗口。"""
        settings = getattr(self.app, "settings", None)
        return bool(getattr(settings, "screenshot_hide_window", False))

    def _set_screenshot_hide(self, hide: bool) -> None:
        """写回全局设置（主窗设置页 / 群聊窗 / 这里共用同一个开关）。"""
        update = getattr(self.app, "update_settings", None)
        if update is not None:
            update(screenshot_hide_window=bool(hide))
        else:                                  # 测试里的假 app 没有这个口
            setattr(self.app.settings, "screenshot_hide_window", bool(hide))
        menu = getattr(self, "_shot_menu", None)
        if menu is not None:
            ui_widgets.sync_screenshot_menu(menu, self._screenshot_hide_window())

    def _popup_shot_menu(self) -> None:
        """点 ▾ 弹出那两项截图菜单。

        ★ 不挂 ``setMenu`` 的理由见 :meth:`_build_edit_bar` 里那段注释
        （Qt 会额外画系统小三角并把图标压小）。
        """
        ui_widgets.popup_menu_below(self.shot_arrow, getattr(self, "_shot_menu", None))

    def _pick_screenshot(self) -> None:
        """截图：走 app 的截图入口，截完把图放进输入区等发送。

        ★ 1.9.11（§2.151）用户原话：`当选择隐藏当前窗口时，要隐藏聊天窗，截图
        完成后，要自动显示聊天窗并且截下来的图要显示在聊天输入区待发送。`
        —— 以前这颗按钮只是 ``emit(screenshotRequested)``，由主窗藏**自己**再截，
        聊天窗盖在屏幕上照样被截进去、截完也不保证回到前台。
        现在把 ``self`` 作为 ``hide_window`` 传下去：藏的、恢复显示的都是本窗。

        拿不到 app 的截图入口时退回老信号（主窗那条路），至少不会变成"点了没反应"。
        """
        starter = getattr(self.app, "start_screenshot", None)
        if starter is None or not starter(self._on_shot_done, self, self):
            self.screenshotRequested.emit(self.peer_ip)

    def _on_shot_done(self, path: str) -> None:
        """截图落盘后：聊天窗回到前台 + 图放进输入区（点「发送」才真发）。"""
        if path:
            self.show()
            self.raise_()
            self.activateWindow()
            self.add_pending_image(path)

    # ------------------------------------------------------------------
    # 收发
    # ------------------------------------------------------------------

    def add_pending_image(self, path: str) -> None:
        """把一张图片放进输入区等发送（截图完成时调用，§2.36 用户要求）。

        只在输入框里显示缩略图 + 记下路径；**不直接发送** —— 用户在输入区
        看到图、点「发送」才真正发出去（和原版行为一致）。
        """
        if not path or not os.path.isfile(path):
            return
        self._pending_images.append(path)
        image = QImage(path)
        if not image.isNull():
            # ★★ 1.9.75（§2.229）：`THUMB_WIDTH` 定义在 **ChatInput** 上
            #   （1.9.57 把 240 改成 360 时挪过去的），窗口这边还写着
            #   `self.THUMB_WIDTH` ⇒ `AttributeError` ⇒ **图进了待发队列但一张
            #   缩略图都没插**，用户点「图片」只看到输入区空的（打包版没有控制台，
            #   连报错都看不见）。多选时异常还会中断循环，只剩第 1 张。
            limit = self.input.THUMB_WIDTH
            if image.width() > limit:
                image = image.scaledToWidth(limit, Qt.SmoothTransformation)
            cursor = self.input.textCursor()
            cursor.movePosition(QTextCursor.End)
            cursor.insertImage(image)
            cursor.insertText("\n")
        self.input.setFocus()
        self.show()
        self.raise_()
        self.activateWindow()

    def pending_image_count(self) -> int:
        return len(self._pending_images)

    def _on_image_pasted(self, path: str) -> None:
        """剪贴板粘来一张图：只登记待发队列（缩略图由 ``ChatInput`` 插好）。

        ★ 1.9.31（§2.172）用户：`单聊和群聊都不支持复制粘贴图片发送？`
        与截图那条路**共用** ``_pending_images``/「发送(S)」，点发送才真发出去。
        """
        if not path or not os.path.isfile(path):
            return
        self._pending_images.append(path)

    def _on_send(self) -> None:
        """「发送(S)」：文本 + 右下**待发送队列**一起发出去。

        这是原版行为 —— 拖进来的文件先进"发送文件监视"，点这颗按钮才真的发。
        所以判空条件是"文本和队列**都**是空的"，纯发文件（不带一句话）也要能发。
        """
        # ``toPlainText()`` 会把输入框里的内嵌图渲染成 U+FFFC（对象替换符）。
        # 不剔掉它的话，"只发截图"会被当成"有文字"，对端会收到一个乱码占位符
        # （实测 sendText 发出的是 '\ufffc'）。截图本身走 _pending_images 发。
        # ★ 1.9.42：表情是位图 + ``ImageAltText`` 存的，必须用 serialize_text()
        #   还原成报文码（它同时承担"剔掉截图缩略图"的职责）。
        text = self.input.serialize_text().strip()
        paths = self.send_panel.pending_paths()
        images = list(getattr(self, "_pending_images", []))
        if not text and not paths and not images:
            return

        self.input.notify_stopped()
        if images:
            # 截图先发内嵌图（对方聊天框直接看到图），再发文字/文件。
            self._pending_images = []
            self.input.clear()
            for image_path in images:
                try:
                    self.app.send_image(self.peer_ip, image_path)
                except (OSError, ValueError) as exc:
                    self.append_system(tr('发送图片失败：{0}').format(exc), kind="warn")
        if paths:
            # 附件跟着这条文本消息一起协商（引擎就是这么设计的）。
            # 先清空队列：传输过程中再点一次「发送」不该把同一批文件发两遍。
            self.send_panel.clear_pending()
            self.sendFiles.emit(self.peer_ip, paths, text)
        elif text:
            # 只发截图时 text 是空的 —— 不能顺手发一条空消息出去。
            self.sendText.emit(self.peer_ip, text)

        if self.app.settings.clear_input_after_close:
            self.input.clear()
        if self.close_after_box.isChecked():
            self.close()

    def _forward_recent(self) -> None:
        """转发**最近接收到**的那条消息给当前对话的人。

        原版 V2.1 的更新说明是"转发消息(发送按钮旁边的箭头菜单里)"，
        V2.2 补了一句"转发消息时可以转发**最近接收到的文件**" —— 两句话
        合起来把语义钉死了：入口在发送按钮的下拉里，内容取**最近收到的**
        （与当前对话对象是谁无关，就是"把刚收到的东西再发给眼前这个人"）。

        三种形态分开处理：
          * **文字** → 原样再发一次；
          * **文件** → 本地存在的附件跟着一起发（缺的明确告知，不静默丢）；
          * **内嵌图片** → 按图片转发，收端在聊天框里直接看到图而不是一个文件。
        """
        messages = getattr(self.app.conversation(self.peer_ip), "messages", None) or []
        recent: Optional[Message] = None
        for msg in reversed(list(messages)):
            if msg.direction == Direction.IN and msg.kind != MessageKind.SYSTEM:
                recent = msg
                break
        if recent is None:
            self.append_system(tr("还没有收到过消息，没有可转发的内容。"), kind="warn")
            return

        text = (recent.text or "").strip()
        paths = [
            att.local_path
            for att in recent.attachments
            if att.local_path and os.path.exists(att.local_path)
        ]
        missing = len(recent.attachments) - len(paths)

        if recent.kind == MessageKind.IMAGE and len(paths) == 1:
            try:
                self.app.send_image(self.peer_ip, paths[0])
            except (OSError, ValueError) as exc:
                self.append_system(tr('转发图片失败：{0}').format(exc), kind="warn")
                return
            self.append_system(tr("已转发最近收到的图片。"))
            return

        if not text and not paths:
            hint = tr("最近收到的消息没有可转发的内容")
            if missing:
                hint += tr('（{0} 个附件不在本地，可能还没接收）').format(missing)
            self.append_system(hint + "。", kind="warn")
            return

        if paths:
            self.sendFiles.emit(self.peer_ip, paths, text)
            note = tr('已转发最近收到的消息（{0} 个文件）').format(len(paths))
        else:
            self.sendText.emit(self.peer_ip, text)
            note = tr("已转发最近收到的消息")
        if missing:
            note += tr('；{0} 个附件不在本地，未转发').format(missing)
        self.append_system(note + "。")

    def _pick_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, tr("选择要发送的文件"))
        if paths:
            self._send_paths(paths)

    def _pick_folder(self) -> None:
        path = QFileDialog.getExistingDirectory(self, tr("选择要发送的文件夹"))
        if path:
            self._send_paths([path])

    def _send_paths(self, paths: list[str]) -> None:
        """把文件放进**右下待发送队列**，不立刻发出去。

        原版就是这样：拖进来 / 选好文件只是"排队"，点「发送(S)」才真的发。
        队列可见性要顺手保证一下 —— 用户把右侧折叠起来之后，
        拖进来的文件必须还能看见，否则会以为"拖了没反应"。
        """
        added = self.send_panel.add_pending(paths)
        if added:
            self._show_side_panel()
            # ★ §2.68 用户点名：原版把文件拖进来 / 选进来**只**在右下角出现一行，
            #   消息区一句话都不说（"已加入发送队列"是我们的发明，原版没有）。
            #   别再加回来 —— 消息区只放真正的聊天内容和系统级故障提示。

    def _on_files_pasted(self, paths: list[str]) -> None:
        """剪贴板粘来文件（非单个图片）：进右下「待发送」队列，不写输入框。

        与拖放 / 「选择文件」同一条路（``_send_paths``）—— 点「发送(S)」才发。
        """
        if paths:
            self._send_paths(paths)

    # ---- 拖放 ----

    def _drop_widgets(self) -> tuple:
        """拖放接管的四个控件（消息区 / 输入框 及其 viewport）。

        过滤器装在 QApplication 上（见 ``eventFilter``），会收到**所有**窗口的
        事件，所以要有一份白名单，别把拖到主窗的文件也塞进这个聊天窗。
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
        """把消息区与输入框的拖放接管过来。

        ``QTextEdit`` / ``QTextBrowser`` 自己就接拖放，但它们对"文件 URL"的处理
        是**当纯文本插进去** —— 用户把文件拖到输入框上，会得到一行
        ``file:///C:/...``，而不是把文件放进待发送队列。消息区能侥幸管用是因为
        事件被冒泡回了窗口，但那是 Qt 的实现细节，不该依赖。

        所以在这两个控件（以及它们的 viewport）上装事件过滤器，
        **明确**把带 URL 的拖放拦下来交给 :meth:`_send_paths`。
        """
        for widget in self._drop_widgets():
            widget.installEventFilter(self)

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802
        paths = paths_from_mime(event.mimeData())
        if paths:
            event.acceptProposedAction()
            self._send_paths(paths)

    # ------------------------------------------------------------------
    # 消息
    # ------------------------------------------------------------------

    def load_history(self, limit: int = PAGE_SIZE) -> None:
        """重新渲染最近 ``limit`` 条消息。

        ``since`` = 这个对端的「消空内容」游标（§2.73）：清空过就只读之后的消息，
        所以**关掉聊天窗再打开仍然是空的**，不会把清掉的内容又捞回来。

        :param limit: ``0`` 或负数 = **一条都不渲染**（开窗时的默认行为，
            见 :data:`HISTORY_ON_OPEN`）。⚠️ 不能直接让它落到下面的切片
            ``messages[-limit:]``：``-0`` 就是 ``0``，``messages[0:]`` 会把
            **全部**历史铺出来 —— 正好和要求相反。
        """
        if limit <= 0:
            # 换肤重建 / 切对端时窗口是**复用**的，必须显式清一次，
            # 否则上一次渲染的内容还挂在文档里。
            self._loaded_all = False
            self.message_view.reload_messages([], self._peer_name())
            return
        messages = self.app.engine.history_messages(
            self.peer_ip, limit=limit + 1, since=self._cleared_at()
        )
        self._loaded_all = len(messages) <= limit
        self.message_view.reload_messages(messages[-limit:], self._peer_name())

    def load_more(self) -> None:
        """上翻加载更早的消息，并尽量保持原来的视觉位置。"""
        current = self.message_view.uid_count()
        messages = self.app.engine.history_messages(
            self.peer_ip, limit=current + PAGE_SIZE + 1, since=self._cleared_at()
        )
        if len(messages) <= current:
            self._loaded_all = True  # 别再为同一个事反复查库
            self.append_system(tr("没有更早的消息了"))
            return

        old_height = self.message_view.content_height()
        self.message_view.reload_messages(messages, self._peer_name())
        delta = self.message_view.content_height() - old_height
        bar = self.message_view.verticalScrollBar()
        bar.setValue(max(0, min(bar.maximum(), delta)))
        self._loaded_all = False

    def _maybe_load_more(self, value: int) -> None:
        """滚到顶就加载更早的消息（§2.73：右键菜单里那一项照原版去掉了）。

        ``reload_messages`` 会重置滚动位置，从而再次触发 ``valueChanged`` ——
        用 ``_loading_more`` 挡住重入，否则一路把全部历史读进来。
        """
        if value != 0 or self._loading_more or self._loaded_all:
            return
        # 内容不足一屏时 ``maximum() == 0``，这种"顶"不是用户翻上去的
        if self.message_view.verticalScrollBar().maximum() <= 0:
            return
        self._loading_more = True
        try:
            self.load_more()
        finally:
            self._loading_more = False

    def append_message(self, msg: Message) -> None:
        """追加一条消息（收到新消息或自己发出时）。"""
        if msg.peer_ip != self.peer_ip:
            return
        if self.message_view.has_uid(msg.uid):
            self.update_message(msg)
            return
        self.message_view.append_message(msg, self._peer_name())

    def update_message(self, msg: Message) -> None:
        """消息状态变化（送达回执 / 发送失败 / 图片下载完）时刷新那一条。

        ⚠️ **必须尊重 ``update_message`` 的返回值**。它返回 ``False`` 表示
        文档里根本没有这条消息，此时**要改成追加** —— 这条约定一直写在
        :meth:`MessageView.update_message` 的 docstring 里，但这里曾经把返回值
        丢了，于是：**自己发出的每一条消息都看不见**（含截图/图片表情）。
        原因是 ``LinxApp._emit_message`` 把 OUT 方向的消息发到 ``messageUpdated``
        信号（那是给"状态更新"用的），新消息走这里时文档里还没有它，
        ``update_message`` 返回 False 之后就什么都不做 —— 消息静默消失。
        收方向走 ``messageReceived`` → ``_on_message``，所以"对方发来的看得见、
        自己发的看不见"，症状很容易被误判成"没发出去"。
        """
        if msg.peer_ip != self.peer_ip:
            return
        if not self.message_view.update_message(msg, self._peer_name()):
            # 文档里没有这条 —— 是**新消息**，走追加
            self.append_message(msg)

    def append_system(self, text: str, *, kind: str = "notice") -> None:
        self.message_view.append_system(text, kind=kind)

    # ---- 本地提示落库（§2.79）----

    def append_notice(self, text: str) -> None:
        """写一条**要进历史记录**的本地提示。

        §2.70 当年把这些提示定成"只在聊天区留痕、不进历史"，用户现在要求
        "类似这样的提示信息也要作为历史记录保存下来可查"，于是补一个出口：
        先照旧渲染，再落一条 ``kind=SYSTEM`` 的记录。
        """
        self.message_view.append_system(text)
        self._remember_note(text)

    def _remember_note(self, text: str, note: str = "") -> None:
        """把一条本地提示存进历史库（``kind=SYSTEM``）。

        ``note`` 只给"文件 X 接收完成"用：这时 ``text`` 是**文件名**、
        ``note`` 是**保存路径**，重开聊天窗才拼得回原来那句（§2.79）。

        存不进去**绝不**影响界面 —— 提示已经显示了，写库失败只记日志。
        """
        history = getattr(getattr(self.app, "engine", None), "history", None)
        if history is None:
            return
        try:
            history.add_message(
                Message(
                    peer_ip=self.peer_ip,
                    peer_name=self._peer_name(),
                    text=text,
                    note=note,
                    direction=Direction.IN,
                    kind=MessageKind.SYSTEM,
                    timestamp=time.time(),
                )
            )
        except Exception:  # noqa: BLE001 - 记提示失败不该弹框/中断传输
            log.exception("保存本地提示失败：%s", text)

    # ---- 接收完成提示（§2.70）----

    def note_receive_done(self, task) -> None:
        """一个文件收完：照原版在消息区留「文件 X 接收完成， 保存路径： “…” 。」。

        收完的那个文件后面还要跟一行「打开文件 / 打开所在文件夹 / 删除 /
        永久删除」—— 链接由 :class:`MessageView` 自己渲染和响应。

        整批收完时再补一条汇总（:meth:`_maybe_note_batch_done`）：原版是
        "每个文件一行 + 最后一行「文件全部接收完成。 总共大小: …」。

        ★ §2.79：从 1.5.15 起这两行**进历史记录**（``text``=文件名、
        ``note``=保存路径）。用户原话："类似这样的提示信息也要作为历史记录
        保存下来可查。"
        """
        if getattr(task, "attachment", None) is None:
            return
        self.message_view.append_receive_done(task)
        name = getattr(task.attachment, "name", "") or ""
        path = getattr(task, "local_path", "") or ""
        if path:
            self._remember_note(name, note=path)
        else:
            # 没有保存路径（下载失败/被取消）：只存一句能读的说明，别存个空名
            self._remember_note(tr('文件 {0} 接收完成（没有保存路径）。').format(name))
        self._maybe_note_batch_done(task)

    def _maybe_note_batch_done(self, task) -> None:
        """这一批（同对端、同报文号）全部落地后，补一行汇总。

        ★ 必须按 ``packet_no`` 分组并**记住已经汇总过**：``_on_transfer`` 是
        逐文件触发的，不记的话最后一个文件会被反复算成"批量结束"。
        """
        engine = getattr(self.app, "engine", None)
        if engine is None or not hasattr(engine, "all_transfers"):
            return
        key = f"{task.peer_ip}|{task.packet_no}"
        if key in self._summarized_batches:
            return
        try:
            batch = [
                t
                for t in engine.all_transfers()
                if t.peer_ip == task.peer_ip
                and t.packet_no == task.packet_no
                and t.direction == task.direction
            ]
        except Exception:  # noqa: BLE001 - 汇总提示失败不该影响主流程
            log.exception("取传输任务列表失败")
            return
        if not batch:
            return
        finished = [t for t in batch if t.state in (TransferState.DONE, TransferState.FAILED)]
        if len(finished) < len(batch):
            return  # 还有没传完的
        self._summarized_batches.add(key)
        done = [t for t in batch if t.state == TransferState.DONE]
        if done:
            self.message_view.append_receive_all(done)
            self._remember_note(receive_all_text(done))

    def clear_view(self) -> None:
        """消空内容：**只清显示，一个字都不多写**（§2.73）。

        原版清完就是一片空白 —— 以前这里会再补一行
        ``ⓘ 已清空显示（聊天记录仍保留在本地…）``，用户明确要求去掉。

        清空**要持久**：给这个对端记一个时间游标（``view_clear`` 表），
        聊天窗重开时 ``load_history`` 只读游标之后的消息，所以关掉再打开
        还是空的。**记录一条都不删** —— 「记录」窗口照样查得到。
        """
        try:
            self.app.engine.history.mark_view_cleared(self.peer_ip)
        except Exception:  # noqa: BLE001 - 记游标失败不该让界面清不掉
            log.exception("写「消空内容」游标失败")
        self.message_view.clear_all()

    def _cleared_at(self) -> float:
        """这个对端的「消空内容」时间游标（没消空过就是 0）。"""
        try:
            return self.app.engine.history.view_cleared_at(self.peer_ip)
        except Exception:  # noqa: BLE001 - 读失败就当没清空过
            log.exception("读「消空内容」游标失败")
            return 0.0

    # ---- 消息区右键菜单（§2.73）----

    #: 消息区（非图片位置）右键菜单，照原版：``复制(&C)`` / ``全选(&A)`` / ``消空内容(&C)``，
    #: 三项之间**各有**一条分隔线。``None`` = 分隔线。
    #:
    #: 启用状态也照原版：没有选中内容时"复制"置灰，消息区是空的时候"全选"置灰
    #: （截图里前者两项目都是灰的、只有"消空内容"是黑的）。
    #: ★ 1.9.23（§2.164）：文案与群聊窗共用同一份（``ui/message_menu.py``），
    #: 别再各写一套 —— 以前群聊窗压根没接右键菜单，群图拿不到「另存为」。
    MESSAGE_MENU_ENTRIES: tuple = _TEXT_MENU_ENTRIES

    def _message_menu(self, pos) -> None:
        """消息区右键。

        落在图片上 → 图片专用菜单（§2.72，7 项）；
        其它位置 → 文本流菜单（§2.73，3 项，照原版）::

            复制(C)
            ──────────
            全选(A)
            ──────────
            消空内容(C)
        """
        uid = self.message_view.image_uid_at(pos)
        if uid and self.message_view.image_path(uid):
            self._image_menu(uid, pos)
            return

        show_text_menu(
            self, self.message_view, pos, on_clear=self.clear_view
        )

    # ---- 图片右键菜单（§2.72）----

    #: 图片右键菜单，**逐条照抄原版 3.0.0.1 的菜单字符串表**（UTF-16LE，
    #: ``feiq.exe`` 中的块 ``0xacae80`` 附近），连分隔线位置一起照：
    #:
    #: ``复制(&C)`` / ``复制成图片格式(&B)`` / ``查看和编辑图片内容(&E)`` /
    #: ``全选(&A)`` / ``消空内容(&C)`` / ``另存为...(&S)`` / ``添加到表情库(&T)``
    #:
    #: ★ 第 5 项原版就是 **"消空内容"**（不是"清空内容"）：字符串表里另有一条
    #: ``清空内容``，出现在"关闭对话框后清空内容"那句说明里，两者是不同的串。
    #: ★ ``另存为...(&S)`` 是**三个点在前、助记字母在后**，界面上显示
    #: ``另存为...(S)``；写成 ``另存为(&S)...`` 显示出来就成了 ``另存为(S)...``。
    #: ★ 只有前 6 项之间有分隔线，``另存为`` 与 ``添加到表情库`` 之间**没有**。
    #:
    #: ``None`` 表示分隔线。
    IMAGE_MENU_ENTRIES: tuple = _IMAGE_MENU_ENTRIES

    def _image_menu(self, uid: str, pos) -> None:
        """图片右键菜单 —— 7 项，顺序 / 文案 / 分隔线全照原版（§2.72）。

        ★ 1.9.23（§2.164）：实现搬进 ``ui/message_menu.py``，群聊窗共用同一份。
        """
        show_image_menu(
            self, self.message_view, uid, pos, on_clear=self.clear_view
        )

    def _show_image_content(self, uid: str) -> None:
        """「查看和编辑图片内容」= 原版那个「编辑图片」窗口（§2.42 / §2.164）。

        §2.42 当年删的是**双击图片**触发的那条路径（它会干扰选词）；1.9.29
        又按用户新要求把双击加回来了（§2.170，实现在 ``MessageView`` 里，
        群聊窗共用同一份）。菜单项这条一直都在。实现搬进 ``ui/message_menu.py``。
        """
        show_image_content(uid, self.message_view, self)


    def _copy_image_file(self, uid: str) -> None:
        """「复制」= 把**文件本身**放进剪贴板（粘到资源管理器是一个文件）。

        和「复制成图片格式」刻意分开：原版也是两项，一个给"当文件用"，
        一个给"粘进 Word/画图"。实现共用（§2.164）。
        """
        copy_image_file(uid, self.message_view)

    def _copy_image_bitmap(self, uid: str) -> None:
        """「复制成图片格式」= 位图进剪贴板（CF_DIB），可直接粘进 Word / 画图。"""
        copy_image_bitmap(uid, self.message_view, self)

    def _save_image_as(self, uid: str) -> None:
        """「另存为…」：位图按所选后缀重编码；读不出位图的（GIF 动图等）原样拷字节。"""
        save_image_as(uid, self.message_view, self)

    def _add_image_to_faces(self, uid: str) -> None:
        """「添加到表情库」：登记进默认表情组（会复制进 CustomFace 目录）。"""
        add_image_to_faces(uid, self.message_view, self)

    def _copy_all(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.message_view.plain_text())

    # ------------------------------------------------------------------
    # 状态提示
    # ------------------------------------------------------------------

    def set_peer_typing(self, typing: bool) -> None:
        self._peer_typing = typing
        self._update_presence_hint()

    def _update_presence_hint(self) -> None:
        """只在「对方正在输入」时浮一条提示（§2.62）。

        ⚠️ 原版聊天窗里**没有**"对方已离线"这一行 —— 离线状态在标题栏
        已经有「- 离线」后缀了。以前这条常驻在消息区下方，既占布局又把
        整窗往下顶 20px（用户："提示栏、提示信息的位置也要 1:1"），
        现在改成只在输入中短暂浮出、不占任何布局空间。
        """
        online = self.app.is_online(self.peer_ip)
        show = self._peer_typing and online
        if show:
            self.presence_hint.setText(
                tr('<span style="color:{0};font-size:8pt">对方正在输入…</span>').format(self.palette.primary_dark)
            )
        self.presence_hint.setVisible(show)
        self._place_presence_hint()

    def _place_presence_hint(self) -> None:
        """把浮动提示条贴到消息区**左下角**（§2.62：它是浮层，不占布局）。"""
        hint = getattr(self, "presence_hint", None)
        view = getattr(self, "message_view", None)
        if hint is None or view is None or hint.isHidden():
            return
        hint.adjustSize()
        w = min(hint.sizeHint().width(), max(0, view.width() - 4))
        h = hint.sizeHint().height()
        hint.setGeometry(2, max(0, view.height() - h - 2), w, h)
        hint.raise_()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._place_presence_hint()

    # ---- 接收邀约（右上「要接收的文件」）----

    def add_offer(self, offer: PendingOffer) -> None:
        """把一条文件邀约挂进右上「要接收的文件」，**消息区不插任何提示**。

        原版收到文件时**不弹接收确认框**，邀约就是右上列表里的一行，由用户点
        「接收 / 全部接收 / 另存 / 全部另存 / 拒收」决定。

        ★ §2.68 用户点名：**不要在聊天显示区同步显示收到的文件名**，原版没有
        那行提示。1.5.x 曾经补过一条 ``f"{发送者} {summary()} 时间 {stamp}。"``
        —— 理由是"窗口没在前台时用户不知道有东西等他处理"，但这跟原版不一致，
        而且右栏会自己冒出来（``_show_side_panel()``）。别再补回来。
        """
        if self.recv_panel.has_offer(offer.packet_no):
            return
        self.recv_panel.add_offer(offer)
        self.recv_panel.setVisible(True)
        self.side_panel.setVisible(True)
        self._rebalance_side_panel()

    def _restore_pending_offers(self) -> None:
        """把引擎里还挂着的「待接收」邀约还原到右栏（§2.141）。

        以前这份状态**只活在窗口控件里**（``TransferPanel.offers``），而聊天窗
        默认 ``release_resource_after_close=True`` —— 关窗即 ``deleteLater``，
        "要接收的文件"那一列跟着没，对端却还在等。现在权威副本在引擎
        （``engine.pending_offers(ip)``），窗口只是视图，造出来时按 ip 取回来。

        顺带把**正在传的**行也补上：那些任务在引擎 ``_tasks`` 里一直活着，
        但面板只在进度回调时刷新，新建的窗口会空白好几秒才突然冒出来。
        """
        engine = getattr(self.app, "engine", None)
        if engine is None or not hasattr(engine, "pending_offers"):
            return
        try:
            offers = engine.pending_offers(self.peer_ip)
        except Exception:               # noqa: BLE001 - 还原失败不该拦住开窗
            log.exception("还原待接收邀约失败")
            offers = []
        for offer in offers:
            if offer.attachments:
                self.add_offer(offer)   # 里面按报文号去重
        if self.has_any_offer() or self._has_active_incoming():
            self.recv_panel.setVisible(True)
            self.side_panel.setVisible(True)
            self._rebalance_side_panel()
            self.recv_panel.refresh()

    def _has_active_incoming(self) -> bool:
        """这个对端有没有还没结束的**接收**任务（还原右栏时要用）。"""
        engine = getattr(self.app, "engine", None)
        if engine is None or not hasattr(engine, "all_transfers"):
            return False
        try:
            return any(
                task.peer_ip == self.peer_ip
                and task.direction == Direction.IN
                and task.state in (TransferState.PENDING, TransferState.ACTIVE)
                for task in engine.all_transfers()
            )
        except Exception:               # noqa: BLE001
            return False

    def _accept_offers(self, items: list) -> None:
        self._start_offers(items, save_dir=None)

    def _save_offers_as(self, items: list) -> None:
        """「另存」：先问目录，再按目录下载。

        选目录走 :attr:`choose_save_directory` 这个钩子，而不是直接调
        ``QFileDialog`` —— 模态框在自动化测试里会**一直等**（离屏平台没人点它），
        把钩子换掉就能整条链路跑到头。
        """
        directory = self.choose_save_directory()
        if directory:
            self._start_offers(items, save_dir=directory)

    def _default_choose_save_directory(self) -> str:
        return QFileDialog.getExistingDirectory(self, tr("另存到"))

    @staticmethod
    def _group_offer_items(items: list) -> list[tuple[PendingOffer, list]]:
        """把 ``(邀约, 附件)`` 行按邀约分组。

        按 ``id(offer)`` 分组而不是拿 offer 当字典键：``PendingOffer`` 是
        可变数据类，``__hash__`` 是 ``None``，当键会直接 TypeError。
        分组之后**同一份邀约只做一次协商**（引擎的 ``accept_files``
        收的就是"一批附件 + 一个报文序号"）。
        """
        grouped: dict[int, tuple[PendingOffer, list]] = {}
        for offer, att in items:
            entry = grouped.get(id(offer))
            if entry is None:
                entry = (offer, [])
                grouped[id(offer)] = entry
            entry[1].append(att)
        return list(grouped.values())

    def _start_offers(self, items: list, *, save_dir: Optional[str]) -> None:
        """把选中的 ``(邀约, 附件)`` 真正落成下载任务，并从待接收列表里摘掉。"""
        target = save_dir or self.app.settings.download_dir
        for offer, atts in self._group_offer_items(items):
            try:
                self.app.accept_files(
                    offer.peer_ip,
                    atts,
                    packet_no=offer.packet_no,
                    save_dir=save_dir,
                )
            except Exception as exc:  # noqa: BLE001 - 单条失败不该拖垮其它邀约
                self.append_system(tr('接收失败：{0}').format(exc), kind="warn")
                continue
            self._consume_offer(offer, atts)
            names = "、".join(os.path.basename(a.name) for a in atts[:3])
            more = tr(' 等 {0} 个').format(len(atts)) if len(atts) > 3 else ""
            self.append_notice(tr('已开始接收 {0}{1} → {2}').format(names, more, target))
        self.recv_panel.refresh()

    def _reject_offers(self, items: list) -> None:
        for offer, atts in self._group_offer_items(items):
            self.app.reject_files(offer.peer_ip, atts, offer.packet_no)
            self._consume_offer(offer, atts)
        self.recv_panel.refresh()
        if items:
            self.append_notice("已拒收对方发来的文件。")

    def _consume_offer(self, offer: PendingOffer, atts: list) -> None:
        """把已处理的附件从邀约上摘掉；一个不剩就整条移出待接收列表。

        ``offer.attachments`` 在这里就是"**还没处理的附件**"，
        所以直接改它 —— 不能另开一份"已处理"集合，两处状态早晚会走岔。
        接收区是"来件才出现"的：摘空后把它收回去，右栏恢复成原版
        平时只有对方资料 + 发送监视的样子。
        """
        for att in atts:
            if att in offer.attachments:
                offer.attachments.remove(att)
        if not offer.attachments:
            self.recv_panel.remove_offer(offer)
            # ★ 1.9.3（§2.141）：引擎里那份登记是"待接收"的权威副本，收完 /
            #   拒完必须一起注销，否则重开窗口它会带着**旧附件**又冒出来。
            engine = getattr(self.app, "engine", None)
            if engine is not None and hasattr(engine, "forget_pending_offer"):
                engine.forget_pending_offer(offer.peer_ip, offer.packet_no)
            if not self.has_any_offer():
                self.recv_panel.hide()
                self._rebalance_side_panel()

    def has_any_offer(self) -> bool:
        """右栏是否还有待处理的文件邀约。"""
        return self.recv_panel.offer_count() > 0

    # ---- 待发送队列 ----

    def pending_files(self) -> list[str]:
        """当前待发送队列里的本地路径（测试与外部调用用）。"""
        return self.send_panel.pending_paths()

    def set_pending_files(self, paths: list[str]) -> None:
        """兼容入口：把一批路径塞进待发送队列。"""
        self._send_paths(paths)

    # ------------------------------------------------------------------
    # 记录
    # ------------------------------------------------------------------

    def _show_full_history(self) -> None:
        """打开聊天记录。**非模态**（§2.74）：开着记录也能点回聊天窗。

        以前这里是 ``exec()``，模态一开，聊天窗被挡住、点不动，用户"无法回到
        聊天窗"。而且它把 parent 设成聊天窗 —— Windows 上**被拥有的窗口永远
        压在属主上面**，就算改成 ``show()`` 也切不回去。所以：
        ① 不给 parent（独立顶层窗口），② ``show()`` 不 ``exec()``，
        ③ 同一会话只留一个窗口，再点就刷新 + 提到前面。
        """
        from .history_viewer import HistoryViewer

        viewer = getattr(self, "_history_viewer", None)
        if viewer is not None and viewer.isVisible():
            viewer.reload()
            viewer.raise_()
            viewer.activateWindow()
            return

        viewer = HistoryViewer(self.app, self.peer_ip, palette=self.palette)
        viewer.finished.connect(lambda _=0: setattr(self, "_history_viewer", None))
        self._history_viewer = viewer
        viewer.show()

    # ------------------------------------------------------------------
    # 主题
    # ------------------------------------------------------------------

    def apply_palette(self, palette: Palette) -> None:
        """换肤：图标重画、消息区重渲染（字符颜色是写入时固化的）。"""
        self.palette = palette
        self._populate_toolbar()
        self._refresh_input_icons()
        self.message_view.apply_palette(palette, self._self_name())
        self.recv_panel.apply_palette(palette)
        self.send_panel.apply_palette(palette)
        self._toggle_peer_photo(self.photo_btn.isChecked())
        if hasattr(self, "title_bar"):
            self.title_bar.refresh()
        # 已渲染的颜色换不掉，重新读一遍消息。
        # ★ 1.9.6：**数量就按当前可见条数来**（原来是 `max(PAGE_SIZE, uid_count())`）
        #   —— 那条会让"留白开窗"在换肤后突然铺出 200 条历史，正好破坏
        #   §2.145 要的空白。uid_count()==0 时传 0，`load_history` 会清空。
        self.load_history(limit=self.message_view.uid_count())
        self._update_presence_hint()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def closeEvent(self, event) -> None:  # noqa: N802
        self.input.notify_stopped()
        # ★ 1.10.2：覆盖光标是**全局**的，关窗前必须还原，否则会带到别的程序
        try:
            self._set_edge_cursor(Qt.Edge(0))
            self._edge_timer.stop()
        except RuntimeError:
            pass
        # §2.67：抢在 app 上装的事件过滤器必须自己摘掉 —— 聊天窗是每个对端
        # 一个实例，不摘的话关一个窗口就漏一个过滤器，越用越卡。
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        self.closed.emit(self.peer_ip)
        super().closeEvent(event)

    def focus_input(self) -> None:
        self.input.setFocus()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.refresh_title()
        QTimer.singleShot(0, self.focus_input)
        QTimer.singleShot(10, self.message_view.scroll_to_bottom)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() == Qt.Key_Escape and self.app.settings.close_with_esc:
            self.close()
            return
        super().keyPressEvent(event)
