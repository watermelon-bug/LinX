"""群聊窗（§2.82）—— 真群聊，不是"群发"。

和底排那颗「与多人对话」的区别：那颗是**群发**（把同一句话分别私聊发给
N 个人，谁回复都进各自的私聊窗）；这里是**群**：一条消息进同一个会话，
所有人的回复也都落在这个会话里，关掉再打开还在（存在 ``grp:<群号>`` 会话下）。

::

    ┌ 群聊 ──────────────────────────────────────────────┐
    │ ┌ 我的群 ─────┐ │ 研发组   3 人 · 在线 2        [成员…] │
    │ │ 研发组  3   │ │ ┌ 消息区（连续文本流）──────────┐ │
    │ │ 运维组  2   │ │ │ 2026-10-26            ← 日期头 │ │
    │ │             │ │ │ 张三 20:15:02                 │ │
    │ └─────────────┘ │ │   这周五评审                   │ │
    │ [新建][改名][删] │ └───────────────────────────────┘ │
    │                 │ ［输入框］              [发送(S)]   │
    └─────────────────────────────────────────────────────┘

三条设计约束：

* **群是本地定义、大家一起长出来的**：谁收到别人发来的新群号，就自动建一个
  本地群（成员先记成"发消息的人"），所以他可以直接回复。1.8.4 起已经能和
  原版真正互通（``0xC5/0xC9/0xC6`` 邀请与成员上报 + 组播群消息），
  群共享清单也走同一条群通道（§2.93），不需要任何服务器。
* **只对在线成员发**：离线成员发不出去就是发不出去（原版也不替离线好友攒
  消息），界面上老实告诉用户"已发给 2 人，李四离线"。
* **不抢焦点、非模态**（§2.74）：开着群聊照样能点主窗。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Optional

from PySide6.QtCore import QEvent, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QImage, QKeyEvent, QTextCursor
from shiboken6 import isValid

from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFontDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QSplitter,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..model import groups as groups_mod
from ..model.message import Message
from . import emoticons as emo
from . import icons as icons_mod
# ★ 1.9.15（§2.155）：输入框直接复用单聊窗那颗 —— 它支持插图（QTextEdit 系），
#   截图才能像单聊窗一样"插在输入框里"。chat_window 不 import group_chat，无环。
from .chat_window import ChatInput
from .group_dialogs import (
    EditGroupDialog,
    GroupShareDialog,
    IdentityDialog,
    ManageMembersDialog,
    NewGroupDialog,
)
from .message_view import MessageView
from .message_menu import show_image_menu, show_text_menu
from .theme import Palette, get_palette
from . import widgets
from .widgets import EmoticonPicker, paths_from_mime
from ..i18n import tr, TrTable

#: 群聊窗一次读多少条历史。群聊量级不大，150 条足够覆盖"今天聊的"。
PAGE_SIZE = 150

#: 切到某个群时**回显多少条历史**。``0`` = 不回显，消息区留白。
#:
#: ★ 1.9.6（§2.145）与私聊窗同一条要求：
#:   `打开对话框或者群窗口，不要显示最后的消息，要显示空白`
#:
#: 历史没丢：工具栏那颗时钟（「查看完整群聊天记录」）走 ``HistoryViewer``，
#: 不经过这里。切群也算"重新打开一个会话"，一律留白 —— 否则用户点几下群名，
#: 每换一个就刷出一屏旧消息，正是要避免的那种。
HISTORY_ON_OPEN = 0

# ======================================================================
# 群聊窗几何 —— 全部照原版截图 ``_ref/_orig_group.png``（595×525）量，
# 客户区实测 ``x3..589 / y4..521`` ⇒ 587×518。
# ======================================================================

#: 客户区尺寸。原版客户区实测 587×518，但其中 y4..42 那 39px 是 FeiQ **自己
#: 画的标题栏**（换肤窗）—— 我们用原生标题栏，那 39px 由 Windows 出，所以
#: 客户区取 ``587×(518-39)=587×479``，外框总高仍落在 518~525 这一档。
#: ⚠️ ``resize()`` 给的是**客户区**尺寸（不含标题栏和边框），别把边框也算进来。
_WINDOW_SIZE = (587, 479)

#: 最小可拖到的大小：右栏 179 + 左侧消息区/按钮挤得下的最小宽度。
_MIN_WINDOW_SIZE = (520, 430)

#: 顶部图标带高 42 —— 原版 y43..84（图标 28~30px 居中）。
_BAND_HEIGHT = 42

#: 右栏宽 179 —— 原版竖直分隔线在 x=411，窗口右边缘 589 ⇒ 179（含 1px 边框）。
_RIGHT_WIDTH = 179

#: 格式条高 30 —— 原版 y392..421，底色 ``#E8F5F1``。
_FMT_HEIGHT = 30

#: 输入区最小高 78 —— 原版 y422..499（白底，一直顶到右下那颗按钮上面）。
_INPUT_MIN_HEIGHT = 78

#: 底排高 22 —— 原版 y500..521。
_FOOT_HEIGHT = 22

#: 显示区与输入区之间那条可拖分隔条的厚度。用格式条同色画，30 = 27 + 3。
_SPLIT_HANDLE = 3

#: 滚动条厚度 12 —— 与多人对话窗同一条实测值（原版两端没有箭头）。
_SCROLLBAR_HEIGHT = 12

#: 主窗口「群」视图里**右键群名**的菜单（1.8.18，§2.106）。
#:
#: 项名与顺序照用户提供的原版截图**逐字**抄，``None`` = 分隔线。
#: ⚠️ 这 6 项在原版截图里**都不带省略号**（和群聊窗左栏那张旧菜单不同，
#: 那张带 ````…````）。抄文案要连标点一起抄，别自己补。
GROUP_NODE_MENU_ENTRIES = TrTable((
    tr("发群组消息"),
    tr("给群组成员发送文件"),
    tr("修改群组资料"),
    tr("成员管理"),
    tr("群消息设置"),
    None,
    tr("退出该群"),
))

#: 「群消息设置」子菜单的 5 个开关：``(配置键, 文案, 默认值)``。
#: 勾选态来自群配置的 ``msg_options``（真实配置，不是摆设）。
GROUP_MSG_OPTIONS = TrTable((
    ("notify", tr("接收并提示消息"), True),
    ("autopopup", tr("自动弹出消息"), False),
    ("count_only", tr("消息来时只显示消息数目"), False),
    ("show_content", tr("消息框提示信息内容"), True),
    ("block_all", tr("阻止一切该群的消息"), False),
))


def build_group_node_menu(
    parent,
    group: Optional[dict],
    *,
    on_chat,
    on_files,
    on_profile,
    on_members,
    on_option,
    on_leave,
) -> "QMenu":
    """生成「右键群名」菜单（原版 6 项，§2.106）。

    抽成模块级函数是为了**能被测试直接比较项名和顺序** —— 菜单本身就是
    "和原版一不一样"的判据（和 ``ChatWindow.IMAGE_MENU_ENTRIES`` 同一套路）。
    群为 ``None``（右键点空了）时全部置灰。
    """
    menu = QMenu(parent)
    has = group is not None
    actions = {}

    act = menu.addAction(GROUP_NODE_MENU_ENTRIES[0])
    act.setEnabled(has)
    act.triggered.connect(lambda: on_chat())
    actions["chat"] = act

    act = menu.addAction(GROUP_NODE_MENU_ENTRIES[1])
    act.setEnabled(has)
    act.triggered.connect(lambda: on_files())
    actions["files"] = act

    act = menu.addAction(GROUP_NODE_MENU_ENTRIES[2])
    act.setEnabled(has)
    act.triggered.connect(lambda: on_profile())
    actions["profile"] = act

    act = menu.addAction(GROUP_NODE_MENU_ENTRIES[3])
    act.setEnabled(has)
    act.triggered.connect(lambda: on_members())
    actions["members"] = act

    sub = menu.addMenu(GROUP_NODE_MENU_ENTRIES[4])
    sub.setToolTipsVisible(True)
    # 子菜单本身也要能被置灰（没群时点它没有意义）。QMenu 的 addMenu 返回
    # 的是子 QMenu，真正挂在父菜单上的是它的 menuAction()。
    sub.menuAction().setEnabled(has)
    options = dict((group or {}).get("msg_options") or {})
    for key, text, default in GROUP_MSG_OPTIONS:
        a = sub.addAction(text)
        a.setCheckable(True)
        a.setChecked(bool(options.get(key, default)))
        a.setEnabled(has)
        a.triggered.connect(lambda checked, k=key: on_option(k, checked))
    actions["msg_options"] = sub

    menu.addSeparator()
    act = menu.addAction(GROUP_NODE_MENU_ENTRIES[6])
    act.setEnabled(has)
    act.triggered.connect(lambda: on_leave())
    actions["leave"] = act
    return menu


log = logging.getLogger(__name__)


def _skin_of(app) -> str:
    """从配置里取皮肤名（``LinxApp`` 不持有 theme，皮肤只有设置里那份）。"""
    return str(getattr(getattr(app, "settings", None), "skin", "") or "apple_light")


def icons_icon(name: str, palette) -> "QIcon":
    """取工具条图标；纯逻辑测试里没有 QApplication，``icons.icon`` 会给空图标。"""
    return icons_mod.icon(
        name,
        getattr(palette, "on_chat_tool_c", palette.text),
        hover_color=palette.primary,
    )


def self_tag(app) -> str:
    """本机在原版里的那种标识：``(A1B2C3D4E5F6)``。

    原版「修改群资料 → 群主」框里存的就是这个形状（实测值
    ``(A1B2C3D4E5F6)``），不是昵称。我们拿引擎的 ``self_id`` 拼一份，
    没有就退回用户名 —— 界面上是只读字段，形状对得上就够了。
    """
    uid = str(getattr(getattr(app, "engine", None), "self_id", "") or "")
    if not uid:
        uid = str(getattr(getattr(app, "settings", None), "user_name", "") or "")
    return f"({uid})" if uid else ""


def create_group_via_dialog(app, parent=None, notify=None) -> Optional[dict]:
    """弹「新建群」；点确定就建群、落盘、**发邀请**，返回新群 dict。

    ★ 1.7.12：这段逻辑以前长在 ``GroupChatWindow.new_group()`` 里，而主界面的
    「新建群」菜单为了调它必须先 ``open_group_chat()`` —— 于是点一次「新建群」，
    **先弹出一个空荡荡的群聊窗口**，再在上面叠「新建群」对话框。
    原版实测（README §2.85 ⑥）是"对话框关掉、主窗群列表多一行"，
    **不打开**群窗口。所以抽成自由函数，两个入口都用它。

    ★ 1.8.6：以前这里**只把群写进本地表就返回**，从没调
    ``engine.invite_to_group()`` —— 界面显示"建群成功"，对方却一个 C5/C9/C6
    都没收到，自然不弹邀请、也进不了群，这个 gid 的群消息也被原版丢掉
    （用户："主动建群，对方收不到建群邀请没点同意也显示建群成功了"）。
    现在建完立刻给勾选的成员发三条邀请，并通过 ``notify`` 如实报告结果：
    本地建群成功 ≠ 对方已加入，必须写清"等对方接受"。
    """
    engine = getattr(app, "engine", None)
    if engine is None:
        return None
    dlg = NewGroupDialog(app, parent)
    if dlg.exec() != QDialog.Accepted:
        return None
    values = dlg.values()
    group = groups_mod.create(
        engine.groups(),
        values["name"],
        values["members"],
        notice=values["notice"],
        intro=values["intro"],
        searchable=values["searchable"],
        owner=self_tag(app),
        pwd_owner=values["pwd_owner"],
        pwd_admin=values["pwd_admin"],
        # ★ 群号码用对话框里那个，**从建群第一步就传进去**：wire_gid
        #   必须和展示的群号出自同一个数，不能事后覆盖（§2.90 / 1.8.6）。
        no=values["no"],
    )
    app.update_settings(chat_groups=[dict(g) for g in engine.groups()])
    changed = getattr(app, "groupsChanged", None)
    if changed is not None:
        changed.emit()

    # ★ 1.8.6：立刻给勾选的人发 C5/C9/C6。失败也要说，不许静默当成功。
    members = [ip for ip in (values.get("members") or []) if ip]
    sent, failed = 0, list(members)
    if members:
        try:
            sent, failed = engine.invite_to_group(group["id"], members)
            failed = list(failed)
        except Exception:                       # noqa: BLE001 - 打包版槽异常会静默
            log.exception("新建群后发加群邀请失败")
    if notify is not None:
        if not members:
            notify("群已建在本机；没有勾选成员，对方不会收到邀请")
        elif sent == 0:
            notify("群已建在本机，但加群邀请没发出去（详见 linx.log）")
        elif failed:
            notify(tr('群已建好：已向 {0} 人发邀请，{1} 人失败；等对方接受').format(sent, len(failed)))
        else:
            notify(tr('群已建好：已向 {0} 人发出加入邀请，等对方接受').format(sent))
    return group


def persist_groups(app) -> None:
    """群表落盘 + 通知界面。**必须走 app.update_settings**：引擎改的是内存里的
    Settings 对象，不经过 SettingsManager 就不会写进 settings.json，
    重启后新建的群会消失（§2.82 的老坑）。

    **还必须补一发 ``groupsChanged``**（1.7.11）：主窗口的群列表只在
    ``groupsChanged`` 里重填（``main_window.py`` 的 ``_reload_group_view``），
    而 ``app.update_settings`` 走的是 ``SettingsManager``，**不会**发那个信号
    —— 结果是群已经建进库、群聊窗里也有，主界面的群栏目却还是只有
    「创建或搜索群(双击)」，用户看到的就是"点了确定毫无反应"。
    """
    app.update_settings(chat_groups=[dict(g) for g in app.engine.groups()])
    changed = getattr(app, "groupsChanged", None)
    if changed is not None:
        changed.emit()


def leave_group_dialog(app, group: Optional[dict], parent=None) -> tuple[bool, bool]:
    """「退出该群」的**核心动作**：确认 → 广播 ``0xC8`` → 从群表移除 → 落盘。

    提成模块级函数是因为它有两个调用方（§2.112）：

    * 群聊窗的「退出该群」：``GroupChatWindow.leave_group()``；
    * **主窗群栏目的右键菜单**：以前那里写成 ``_win().leave_group()``，
      ``_win()`` 会先 ``open_group_chat()`` —— 于是"退出群聊"这个动作会先给你
      **弹出一个群聊窗口**（用户原话："退出群聊不要弹出群聊窗口"）。
      退群根本不需要窗口，所以核心动作必须能脱离窗口调用。

    :return: ``(是否真的退了, 是否通知到其他成员)``。用户在确认框点"否"时是
        ``(False, False)``；``group`` 为空时也是。
    """
    if not group:
        return False, False
    if QMessageBox.question(
        parent,
        tr("退出该群"),
        tr('退出「{0}」？\n（本地的聊天记录会保留，群成员里的其他人不受影响）').format(group['name']),
    ) != QMessageBox.Yes:
        return False, False
    notified = False
    leave = getattr(app.engine, "leave_group", None)
    if leave is not None:
        try:
            notified = bool(leave(group["id"]))
        except Exception:                  # noqa: BLE001 - 打包版槽异常静默
            log.exception("退群通知发送失败")
    else:
        # 老引擎没有这个方法：退回"只删本地"
        groups_mod.remove(app.engine.groups(), group["id"])
    persist_groups(app)
    return True, notified


class GroupChatWindow(QDialog):
    """群聊窗。``group_id`` 为空时打开"群列表"态（还没选群）。"""

    #: ★ 1.8.5：双击右栏成员行 → 打开和这个人的**单聊**窗（原版行为）。
    #: 窗口归 MainWindow 管，这里只发 IP，不自作主张再建一个 ChatWindow。
    chatRequested = Signal(str)

    #: ★ 1.9.44（§2.196）：群图在后台线程发完，用这条信号把结果送回主线程
    #: 再动界面（Qt 控件只能在 GUI 线程碰）。载荷是个 dict，见
    #: :meth:`_on_image_send_finished`。
    imageSendFinished = Signal(object)

    def __init__(self, app, group_id: str = "", palette: Optional[Palette] = None):
        # ★ 不给 parent（§2.74）：被拥有的窗口在 Windows 上永远压在属主上面，
        #   点主窗只会看到标题栏闪一下。回收由 MainWindow 管。
        super().__init__(None)
        self.app = app
        self.palette = palette or get_palette(_skin_of(app))
        self._group_id = group_id or ""
        self.setWindowTitle(tr("群聊"))
        # ★ 1.9.9（§2.149）：用户 ``群聊窗口一样这么垃圾，这个还是和单聊差不多的
        #   对标原版啊``。上一版是 517×443 + 四边 8px 留白 + 横向 QSplitter，
        #   而原版是**无留白**的两栏（图标带通宽 / 下面左消息右群栏目）。
        self.resize(*_WINDOW_SIZE)
        self.setMinimumSize(*_MIN_WINDOW_SIZE)
        # 原版是标准窗口（最小化 / 最大化 / 关闭 + 边框可拖）。
        self.setWindowFlags(
            Qt.Window
            | Qt.WindowTitleHint
            | Qt.WindowSystemMenuHint
            | Qt.WindowMinimizeButtonHint
            | Qt.WindowMaximizeButtonHint
            | Qt.WindowCloseButtonHint
        )
        self.setSizeGripEnabled(False)
        self.setModal(False)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        # 图标带**通整窗宽**（原版右边那串泡泡装饰就压在群栏目的正上方）。
        root.addWidget(self._build_band())

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        body.addWidget(self._build_right(), 1)
        # 右栏「群栏目 + 成员列表(n/n)」；成员行行尾 IP 靠横向滚动条看全。
        body.addWidget(self._build_members_panel())
        root.addLayout(body, 1)

        # 原版群聊窗没有左侧群列表 —— 那是主窗「群」视图的东西。
        # 控件照旧建出来（切群 / 右键菜单 / 现有测试都依赖 group_list），
        # 只是**不加入布局**、不显示。
        self._left_box = self._build_left()
        self._left_box.hide()

        # ★ 1.8.7：消息头上的「对话」链接 → 打开和那位群员的单聊窗。
        #   窗口归 MainWindow 管，这里只把 IP 转发出去（§2.93）。
        self.message_view.chatRequested.connect(self.chatRequested.emit)

        self.app.messageReceived.connect(self._on_message)
        self.app.messageUpdated.connect(self._on_message)
        self.app.groupsChanged.connect(self._reload_groups)

        #: ★ 1.9.44（§2.196）：群图**不许在 UI 线程上发**。
        #: ★★ 1.9.46（§2.199）：**排队**发，而且发送期间输入区立刻腾空 ——
        #:   以前是"上一张没发完就拒绝下一句"，图在输入区挂到发完为止，
        #:   用户报障「稍微大点的图全卡在消息编辑区半天没法发送新消息」。
        #:   现在：点发送 → 图立刻从输入区摘走进队列 → 用户可以继续说话，
        #:   后台串行把队列里的批次发完。
        #:   ``_image_send_lock`` 让两张图**串行**发：并发会把两块数据交织在
        #:   同一条线上，对端更难拼。
        self._image_send_lock = threading.Lock()
        self._image_send_busy = False
        #: 等待发送的图片批次（每批 = 一次点击里的若干张）。
        self._image_queue: list[list[str]] = []
        #: 这一批里"文字没发出去"的原因，等图发完一并提示（失败原因不许被
        #: 后面那句"截图已发到群"盖掉 —— §2.157 探针 C 的教训）。
        self._text_retry_note: str = ""
        self.imageSendFinished.connect(self._on_image_send_finished)

        self._reload_groups()
        if self._group_id:
            self._select_group(self._group_id)

    # ------------------------------------------------------------------
    # 左：群列表
    # ------------------------------------------------------------------

    def _build_left(self) -> QWidget:
        box = QWidget()
        box.setFixedWidth(170)
        col = QVBoxLayout(box)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(6)

        col.addWidget(QLabel(tr("我的群")))
        self.group_list = QListWidget()
        self.group_list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.group_list.currentItemChanged.connect(lambda *_: self._on_group_picked())
        # ★ 1.7.8：右键菜单 —— 项名/顺序照原版**群会话菜单**（菜单资源 326）：
        #   发群组消息 / 给群组成员发送文件 / 修改群组资料 / 成员管理 /
        #   群消息设置 / 群文件共享 / 退出该群。1.8.7 起群日志那三项整套删掉，
        #   群文件共享是真入口（§2.93）。
        self.group_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.group_list.customContextMenuRequested.connect(self._show_group_menu)
        col.addWidget(self.group_list, 1)

        row = QHBoxLayout()
        row.setSpacing(4)
        for text, slot in (
            ("新建", self.new_group),
            ("改名", self.rename_group),
            ("删除", self.delete_group),
        ):
            btn = QPushButton(text)
            btn.clicked.connect(slot)
            row.addWidget(btn)
        col.addLayout(row)
        return box

    # ------------------------------------------------------------------
    # 顶：图标带（通整窗宽）
    # ------------------------------------------------------------------

    def _build_band(self) -> QWidget:
        """顶部图标带 —— 原版 42px 高、淡青渐变、左边 4~7 颗彩色大图标。

        ★ 1.9.9（§2.149）三处修正：

        1. **高度 52 → 42**：原版图标带实测 y43..84，按钮不该比带子高。
        2. **删掉右上角那块 ``groupTopDeco`` 白块**：原版那儿是皮肤自带的
           泡泡装饰图，我们没这张位图，硬画一块渐变方框只会像"没加载出来的
           图片"（用户看到的就是一块空白方块）。
        3. **图标被压成小点**：根因是皮肤里那条通用规则
           ``QToolButton { padding: 4px 8px }`` —— 36×40 的按钮里 28×28 的
           彩色图标墨迹只剩 **16×14**（用与本项目无关的空白工程同样复现）。
           修法不是加大按钮，而是给自己的按钮写 ``padding: 0px``；改用
           ``objectName='groupTopTool'`` 交给皮肤管（悬停态也一起有了）。
        """
        band = QWidget()
        band.setObjectName("groupTopBand")
        band.setFixedHeight(_BAND_HEIGHT)
        band.setStyleSheet(
            "#groupTopBand { background: qlineargradient(x1:0,y1:0,x2:0,y2:1,"
            f" stop:0 {self._skin_top()}, stop:1 {self._skin_bottom()});"
            f" border-bottom: 1px solid {self.palette.border}; }}"
        )
        bar = QHBoxLayout(band)
        bar.setContentsMargins(4, 2, 4, 2)
        bar.setSpacing(2)
        self.tool_buttons = []
        for icon_name, tip, slot in (
            ("group-profile", "修改群资料", self.edit_profile),
            ("group-members", "管理成员", self.edit_members),
            ("group-sendfile", "给群成员发送文件", self.send_files_to_members),
            ("group-folder", "群共享文件", self.open_group_share),
        ):
            btn = QToolButton(band)
            # 皮肤里 ``QToolButton#groupTopTool`` 写了 ``padding: 0px`` —— 少了
            # 这一条，通用 ``QToolButton { padding: 4px 8px }`` 会把图标压掉一半。
            btn.setObjectName("groupTopTool")
            btn.setAutoRaise(True)
            btn.setIconSize(QSize(28, 28))
            btn.setIcon(icons_mod.color_icon(icon_name, 28))
            btn.setToolTip(tip)
            btn.setFixedSize(34, _BAND_HEIGHT - 4)
            btn.clicked.connect(slot)
            bar.addWidget(btn)
            self.tool_buttons.append(btn)
        bar.addStretch(1)
        return band

    # ------------------------------------------------------------------
    # 左：消息区 + 输入
    # ------------------------------------------------------------------

    def _build_right(self) -> QWidget:
        """左半窗：消息区 + 可拖动的格式条/输入区 + 底排两颗按钮。

        ★ 1.8.7 逐块照最新左右对照图重做（§2.93）：
          * 消息区白底、**不插日期分隔线**（原版没有那一行）；
          * 格式条淡青底 + 单色图标 + 右侧锁（与单聊窗同款）；
          * 输入区白底、**没有灰色占位文字**；
          * 底排无状态文字，``关闭(C)`` + ``发送(S)▾``（原版就是这两颗）；
          * 显示区与输入区之间是**垂直 QSplitter**，可以拖着调大小。
        """
        box = QWidget()
        col = QVBoxLayout(box)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(0)

        # ★ 1.8.6：原版把「群名 - 群(群号)」写在**窗口标题栏**，窗体里没有
        #   标题行、也没有公告行（公告显示在右栏「群栏目」）。控件保留但不显示，
        #   免得砸掉依赖它们的现有测试与「成员…」入口。
        head = QHBoxLayout()
        head.setSpacing(8)
        self.title_label = QLabel(tr("还没有群"))
        self.title_label.setObjectName("groupTitle")
        self.title_label.hide()
        head.addWidget(self.title_label, 1)
        self.members_btn = QPushButton(tr("成员…"))
        self.members_btn.setEnabled(False)
        self.members_btn.hide()
        self.members_btn.clicked.connect(self.edit_members)
        head.addWidget(self.members_btn)
        col.addLayout(head)

        self.notice_label = QLabel("")
        self.notice_label.setObjectName("groupNotice")
        self.notice_label.setWordWrap(True)
        self.notice_label.setStyleSheet(f"color: {self.palette.text_muted};")
        self.notice_label.hide()
        col.addWidget(self.notice_label)

        # ---- 下半：垂直分隔条（消息区 / 格式条+输入区+底排）----
        self.message_view = MessageView(
            self.palette, self_name=self._self_name(), show_date_divider=False
        )
        self.message_view.setStyleSheet(
            "QTextBrowser#chatView { background: "
            f"{self.palette.list_bg}; border: 0; }}"
        )
        # ★ 1.9.23（§2.164）：消息区右键菜单与单聊窗共用（ui/message_menu.py）。
        #   以前群聊窗**没接** customContextMenuRequested ⇒ 群图右键弹出的是
        #   QTextBrowser 默认菜单（只有复制/全选），拿不到「另存为...」，
        #   用户据此认为"群聊收到图片没法保存"。拖出（§2.44）两窗本来就共用
        #   同一个 MessageView，缺的只是这个入口。
        self.message_view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.message_view.customContextMenuRequested.connect(self._message_menu)

        bottom = QWidget()
        bcol = QVBoxLayout(bottom)
        bcol.setContentsMargins(0, 0, 0, 0)
        bcol.setSpacing(0)

        fmt_widget = QWidget()
        fmt_widget.setObjectName("groupFormatBar")
        # 原版格式条实测 30px（y392..421）。上面那条 3px 的可拖分隔条用**同一个
        # 底色**画（见下面的 vsplit），30 = 27 + 3，视觉上仍是一整条 30px。
        fmt_widget.setFixedHeight(_FMT_HEIGHT - _SPLIT_HANDLE)
        fmt_widget.setStyleSheet(
            # ★ 用 ``chat_foot_c``（皮肤里"底条"那个略深的调），别用 ``chat_edit_c``：
            #   后者在 fluent/purple/sky… 这几个皮肤里就是纯白，于是格式条和下面
            #   的输入区连成一片白，看不出原版那条浅色带（并排图上一眼就是"空"）。
            "#groupFormatBar { background-color: "
            f"{getattr(self.palette, 'chat_foot_c', self.palette.primary_light)};"
            f" border-top: 1px solid {self.palette.border}; }}"
        )
        fmt = QHBoxLayout(fmt_widget)
        fmt.setContentsMargins(4, 2, 4, 2)
        fmt.setSpacing(2)
        self.format_buttons = []
        # ★ 1.8.9：这排以前是**摆设**（只建按钮、没连 ``clicked``），用户点名
        #   「群聊这里的按钮复刻了个摆设，这块按钮和单聊的按钮一样的」。
        #   逐颗接真功能：字体 / 表情 / 图片 / 文件 / 自定义表情 / 记录 / 复制，
        #   最右那颗锁仍是回车发送开关。
        # ★ 1.8.10：**画法也要和单聊窗一模一样**。1.8.9 用的是
        #   ``color_icon()`` 的**彩色** 18px 图标 + 22x24 按钮 + 内联
        #   ``background: transparent; border: 0`` —— 渲染出来是一排彩色小点、
        #   悬停还没反馈，用户直接问「这几个按钮是来搞笑的吗」。
        #   单聊窗（用户认可的形态）用的是 ``icons.icon(name, palette.text)``
        #   单色 17px、22x22 按钮、``objectName='editIcon'`` 交给全局 QSS 管
        #   悬停/按下态，这里照抄同一套参数与同一批图标名。
        for icon_name, tip, slot in (
            ("font", "设置正文字体与字号（只影响本机输入框显示）",
             self._pick_font),
            ("smiley", "插入表情", self._pick_emoticon),
            # ★ 1.9.32（§2.175）：图标换成**剪刀**；▾ 是**单独一颗**小箭头
            #   （原版不是从图标里切一块出来的，见下方按钮构造）。
            ("scissors", "截取屏幕（截完放进输入区待发送）", self._pick_screenshot),
            ("image", "发送图片给群成员（群消息只支持文字，图片按文件发）",
             self._pick_image),
            ("file", "发送文件给群成员", self.send_files_to_members),
            # ★ 「添加自定义表情」这颗**没有**放进来：17px 下和「发送图片」
            #   都长得像"框 + 山"，一排看过去分不清（试过带加号的变体，仍在
            #   这个尺寸糊成一团）。加表情库在"表情库管理"里，不占格式条。
            ("clock", "查看完整群聊天记录", self._show_full_history),
            ("clip", "复制消息区全部文字", self._copy_all),
        ):
            btn = QToolButton(fmt_widget)
            # 单聊窗同款：靠全局 QSS 出悬停/按下背景，别再写内联样式把它盖掉。
            btn.setObjectName("editIcon")
            btn.setAutoRaise(True)
            btn.setFixedSize(22, 22)
            btn.setIconSize(QSize(17, 17))
            btn.setIcon(icons_mod.icon(icon_name, self.palette.text))
            if tip:
                btn.setToolTip(tip)
            btn.clicked.connect(slot)
            if icon_name == "scissors":
                # ★ 1.9.32（§2.175）用户：`这个选项不是在原截图图标上分出一部分
                #   实现的，是单独的一个下拉箭头。` ⇒ 主体（剪刀）直接截图，
                #   旁边**另起一颗** 12px 的小 ▾ 拉出两项菜单，不再用
                #   ``MenuButtonPopup`` 在图标里切走一块。
                self.shot_btn = btn          # 与单聊窗同名，三个窗一致
                shot_box = QWidget(fmt_widget)
                shot_box.setStyleSheet("background: transparent;")
                shot_row = QHBoxLayout(shot_box)
                shot_row.setContentsMargins(0, 0, 0, 0)
                shot_row.setSpacing(0)
                shot_row.addWidget(btn)
                self.shot_arrow = QToolButton(shot_box)
                self.shot_arrow.setObjectName("editIconArrow")
                self.shot_arrow.setAutoRaise(True)
                # ★ 1.9.37（§2.183）：10×22 / 图标 10px（用户要窄一半），
                #   见单聊窗同处注释
                self.shot_arrow.setFixedSize(10, 22)
                self.shot_arrow.setIconSize(QSize(10, 10))
                self.shot_arrow.setIcon(
                    icons_mod.icon("caret-down", self.palette.text)
                )
                self.shot_arrow.setToolTip(tr("截图选项：截图时隐藏 / 显示当前窗口"))
                # ★ 不挂 setMenu（§2.177，理由见单聊窗同处）—— Qt 会多画一个
                #   系统小三角并把 14px 图标压小。
                self._build_screenshot_menu()      # 生成并记到 self._shot_menu
                self.shot_arrow.clicked.connect(self._popup_shot_menu)
                shot_row.addWidget(self.shot_arrow)
                fmt.addWidget(shot_box)
                self.format_buttons.append(btn)
                continue
            fmt.addWidget(btn)
            self.format_buttons.append(btn)
        fmt.addStretch(1)
        # 最右那颗锁（单聊窗同款、同位置）：回车发送开关
        self.format_lock = QToolButton(fmt_widget)
        self.format_lock.setObjectName("editIcon")
        self.format_lock.setAutoRaise(True)
        self.format_lock.setFixedSize(22, 22)
        self.format_lock.setIconSize(QSize(17, 17))
        # 和单聊窗最右那颗锁同一个语义：回车发送开关（默认关 = Enter 只换行）
        self.format_lock.clicked.connect(self._toggle_send_with_enter)
        fmt.addWidget(self.format_lock)
        # 锁也算格式条的一颗：整排仍是 8 颗（7 颗功能 + 回车发送开关）。
        self.format_buttons.append(self.format_lock)
        self._refresh_lock_button()
        bcol.addWidget(fmt_widget)

        # ★ 1.9.15（§2.155）用户：`尼玛你能不能一步到位，直接照搬单聊窗的截图效果`
        #   ⇒ 输入框换成单聊窗那颗 ``ChatInput``（QTextEdit 系）。QPlainTextEdit
        #   塞不进图片，只能另起一条缩略图带；换成富文本后截图直接**插在输入框里**，
        #   和单聊窗一模一样。QSS 选择器也要跟着从 QPlainTextEdit 改成 QTextEdit。
        self.input_edit = ChatInput()
        self.input_edit.setObjectName("groupInput")
        # ★ 不写死高度：分隔条要能拖。原版输入区是白底、没有占位文字。
        self.input_edit.setMinimumHeight(_INPUT_MIN_HEIGHT)
        self.input_edit.setStyleSheet(
            "QTextEdit#groupInput { background: "
            f"{self.palette.panel_bg}; border: 0; }}"
        )
        # Enter / Alt+S 的发送口统一由 :meth:`eventFilter` 拦（和原来一致），
        # 别让 ChatInput 自己再判一次 send_with_enter —— 两个地方判会重复发送。
        self.input_edit.send_with_enter = False
        self.input_edit.installEventFilter(self)
        # ★ 1.9.38（§2.188）：拖进来的文件 = 走「给群组成员发送文件」那条路。
        #   群聊窗**没有**发送队列（原版也没有），所以拖进来就逐人发；关键是
        #   别让 ``ChatInput`` 把 URL 当纯文本插进输入框。
        self.setAcceptDrops(True)
        for _drop_widget in self._drop_widgets():
            _drop_widget.installEventFilter(self)
        # ★ 1.9.31（§2.172）：剪贴板粘进来的图，与单聊窗同一条路 —— 缩略图输入框
        #   自己插好，这里只登记待发队列（别在这边再插一次）。
        self.input_edit.imagePasted.connect(self._on_image_pasted)
        self.input_edit.filesPasted.connect(self._on_files_pasted)
        bcol.addWidget(self.input_edit, 1)

        # 待发送图片（截图）：与单聊窗同构 —— 只记路径，图已插进输入框
        self._pending_images: list[str] = []
        # 待发送文件（剪贴板粘进来的文件，2026-12-19）：点「发送」才发给群成员
        self._pending_files: list[str] = []

        footer = QWidget()
        footer.setObjectName("groupFooter")
        footer.setFixedHeight(_FOOT_HEIGHT)
        footer.setStyleSheet(
            "#groupFooter { background: qlineargradient(x1:0,y1:0,x2:0,y2:1,"
            f" stop:0 {self.palette.primary_light}, stop:1 {self.palette.panel_bg}); }}"
        )
        row = QHBoxLayout(footer)
        # 上下各 1px：``#chatAction`` 自己算出来是 min-height 16 + padding 2 +
        # border 2 = **20**，落进 22px 的底排刚好；留 3px 就会把底边裁掉一条。
        row.setContentsMargins(6, 1, 2, 1)
        row.setSpacing(11)                # 原版两颗按钮间距 11px（x330→340）
        # 原版底排没有状态文字。控件留着（各槽仍往里写提示），只是不显示，
        # 免得"点了没反应"连日志线索都看不到。
        self.status_label = QLabel("")
        self.status_label.setObjectName("groupStatus")
        self.status_label.hide()
        row.addWidget(self.status_label, 1)
        row.addStretch(1)

        # ---- 原版底排就两颗：``关闭(C)`` + ``发送(S)▾``（§2.149）----
        # ★ 上一版是「关闭 + 发送 + 一颗独立小箭头」，那颗箭头被挤到窗体最右边，
        #   和「发送」隔着一大片空白 —— 用户看到的就是"发送按钮旁边有个莫名其妙的
        #   小三角"。原版是一颗按钮自带下拉箭头 ⇒ 用 QToolButton 的
        #   ``MenuButtonPopup``（QPushButton 没有这个能力）。
        #
        # ★★ objectName 必须是 ``chatAction``：皮肤里只有这一条按钮样式，
        #   通用规则 ``QPushButton:flat, QToolButton { border: none }`` 会把
        #   自起名字的按钮去边框 ⇒ 渲染成"光文字"，和关闭那颗完全不像一对。
        # ★ 1.9.36（§2.180）用户：「群聊的窗口无法通过 ALT+C 关闭」。
        #   根因就是这一行：别处写的是 ``关闭(&C)``（`&` = 助记符，Qt 会吃掉并
        #   把 C 画成下划线，**Alt+C 直接触发这颗按钮**），这里当初照着截图
        #   把 ``(&C)`` 写成了 ``(C)`` —— 文字看着一模一样，快捷键却没了。
        #   判据 `tests/test_close_shortcut.py` 三窗一起钉。
        self.close_btn = QPushButton(tr("关闭(&C)"))
        self.close_btn.setObjectName("chatAction")
        self.close_btn.setMinimumWidth(50)       # 原版实测 50px
        self.close_btn.setToolTip(tr("关闭这个窗口"))
        self.close_btn.clicked.connect(self.close)
        row.addWidget(self.close_btn)

        self.send_btn = QToolButton()
        self.send_btn.setObjectName("chatAction")
        self.send_btn.setText(tr("发送(S)"))
        self.send_btn.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.send_btn.setMinimumWidth(68)        # 原版实测 68px（含箭头）
        self.send_btn.setPopupMode(QToolButton.MenuButtonPopup)
        # ★ 菜单里**不放**「Enter 发送」：发送口只有按钮 / Alt+S（§2.75）。
        menu = QMenu(self.send_btn)
        menu.addAction(tr("发送(S)")).triggered.connect(self.send_current)
        menu.addAction(tr("清空输入")).triggered.connect(self.input_edit.clear)
        self.send_btn.setMenu(menu)
        # ★ 别用 setDefaultAction：带 action 的 QToolButton 会按 action 重算
        #   sizeHint，宽度就和关闭那颗对不齐了（多人对话窗踩过，§2.148）。
        self.send_btn.clicked.connect(self.send_current)
        row.addWidget(self.send_btn)
        # 兼容旧名：现有测试与调用方用 ``send_dropdown.menu()`` 拿这张菜单。
        self.send_dropdown = self.send_btn

        # ★ 强制两颗**等高等顶**（实测 offscreen 下 QPushButton 自算 20、
        #   QToolButton 自算 19 —— 差这 1px 就是用户说的"没对齐"）。
        for button in (self.close_btn, self.send_btn):
            button.ensurePolished()
        same_height = max(
            self.close_btn.sizeHint().height(), self.send_btn.sizeHint().height()
        )
        same_height = max(16, min(same_height, _FOOT_HEIGHT - 2))
        for button in (self.close_btn, self.send_btn):
            button.setFixedHeight(same_height)

        bcol.addWidget(footer)

        # ★ 1.9.16（§2.156）：发送结果的**可见**反馈。
        #   status_label 是 hide() 的（原版底排没有状态文字，§2.149），所以以前
        #   "没发出去 / 成员都不在线"这些话用户一句都看不到，只能说"收不到消息"。
        #   这里用一块浮在底排上方的标签：不进布局、不挤按钮、6 秒自己收起。
        self.send_hint = QLabel(self)
        self.send_hint.setObjectName("groupSendHint")
        self.send_hint.setWordWrap(True)
        self.send_hint.setStyleSheet(
            "QLabel#groupSendHint { color: #b71c1c; background: rgba(255,255,255,238);"
            f" border: 1px solid {self.palette.border}; padding: 3px 7px; }}"
        )
        self.send_hint.hide()
        self._hint_timer = QTimer(self)
        self._hint_timer.setSingleShot(True)
        self._hint_timer.timeout.connect(self.send_hint.hide)

        self.vsplit = QSplitter(Qt.Vertical)
        self.vsplit.setObjectName("groupChatSplitter")
        # 分隔条用格式条同色画 —— 原版消息区和格式条之间**没有**这道灰杠。
        self.vsplit.setHandleWidth(_SPLIT_HANDLE)
        self.vsplit.setStyleSheet(
            "QSplitter#groupChatSplitter::handle { background: "
            f"{getattr(self.palette, 'chat_foot_c', self.palette.primary_light)}; }}"
        )
        self.vsplit.addWidget(self.message_view)
        self.vsplit.addWidget(bottom)
        self.vsplit.setStretchFactor(0, 7)
        self.vsplit.setStretchFactor(1, 3)
        self.vsplit.setCollapsible(0, False)
        self.vsplit.setCollapsible(1, False)
        self.vsplit.setSizes([307, 130])      # 原版消息区 307 / 下半 130（437 高）
        col.addWidget(self.vsplit, 1)
        return box

    # ------------------------------------------------------------------
    # 右栏：群栏目 + 成员列表（对标原版群聊窗，§2.85 取证图）
    # ------------------------------------------------------------------

    def _skin_top(self) -> str:
        """渐变起始色：原版位图皮肤用采样色（``profile_from``），否则主色浅调。"""
        pal = self.palette
        return str(getattr(pal, "profile_from", "") or pal.primary_light)

    def _skin_bottom(self) -> str:
        """渐变结束色：``profile_to`` 没填就落到面板底色，保证任何皮肤都协调。"""
        pal = self.palette
        return str(getattr(pal, "profile_to", "") or pal.panel_bg)

    def _build_members_panel(self) -> QWidget:
        """右栏「群栏目 / 成员列表(n/n)」—— **跟随皮肤** + 两条滚动条。

        ★ 1.8.7：原版右栏是极淡的青白色，不是皮肤里的淡紫；成员行左边有
          小人图标；「刷新群成员」那颗按钮要按字宽给足宽度，不然会裁成
          「刷新群成...」。**成员多了要能往下滚**（用户点名），所以纵向
          滚动条显式设成 AsNeeded 并按像素滚（§2.93）。

        ★ 1.9.9（§2.149）：**定宽 179 + 通到底**。上一版挂在横向 QSplitter
          上、只给了 ``setMinimumWidth(150)``，于是窗口一放大右栏就跟着长，
          和原版那种"右栏永远 179、多出来的宽度全给消息区"完全不同；而且
          QSplitter 会多出一条灰色分栏条，原版没有（只有 1px 竖线）。
        """
        box = QWidget()
        box.setObjectName("groupColumn")
        box.setFixedWidth(_RIGHT_WIDTH)
        box.setStyleSheet(
            "#groupColumn { background-color: "
            f"{getattr(self.palette, 'chat_side_c', self.palette.list_bg)};"
            f" border-left: 1px solid {self.palette.border}; }}"
        )
        col = QVBoxLayout(box)
        # 原版「群栏目」这条标题框几乎顶满右栏（x413..586），左右不留白。
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(0)

        title = QLabel(tr("群栏目"))
        title.setObjectName("groupColumnTitle")
        title.setStyleSheet(
            f"background: {self.palette.primary_light};"
            f" border-bottom: 1px solid {self.palette.border}; padding: 3px 4px;"
        )
        col.addWidget(title)
        # 原版「群栏目」下面是一大片空白（公告/群资料区），成员表贴在底部。
        self.column_label = QLabel("")
        self.column_label.setWordWrap(True)
        self.column_label.setAlignment(Qt.AlignTop)
        self.column_label.setStyleSheet("padding-left: 4px;")
        col.addWidget(self.column_label, 3)

        head = QHBoxLayout()
        head.setContentsMargins(2, 0, 2, 0)
        head.setSpacing(4)
        self.member_count_label = QLabel(tr("成员列表(0/0)"))
        head.addWidget(self.member_count_label, 1)
        self.refresh_members_btn = QPushButton(tr("刷新群成员"))
        self.refresh_members_btn.setStyleSheet(
            "QPushButton { padding: 1px 4px; }"
        )
        self.refresh_members_btn.setFixedWidth(
            max(72, self.refresh_members_btn.sizeHint().width())
        )
        self.refresh_members_btn.clicked.connect(self.refresh_members)
        head.addWidget(self.refresh_members_btn)
        col.addLayout(head)

        self.member_list = QListWidget()
        self.member_list.setSelectionMode(QAbstractItemView.NoSelection)
        # 行尾是 IP，原版**常显**一条底部横向滚动条（截图里成员行被切成
        # `RC (A1B2C3D4E5F6) (DESKTOP...`，靠它看全）—— 别用省略号吃掉。
        self.member_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        self.member_list.setTextElideMode(Qt.ElideNone)
        self.member_list.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        # 群员多了要能往下滚，不能被上面那块「群栏目」挤到看不见。
        self.member_list.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.member_list.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.member_list.setMinimumHeight(64)
        self.member_list.setStyleSheet(
            "QListWidget { background: "
            f"{self.palette.panel_bg}; border: 0;"
            f" border-top: 1px solid {self.palette.border}; }}"
        )
        # 底部那条 12px 亮色滚动条：与多人对话窗用的是**同一套**实测值
        # （原版 ``#E8F5F1`` 底 + ``#8BBB7A`` 滑块 + 两端没有箭头）。
        if getattr(self.palette, "is_apple", False):
            self.member_list.horizontalScrollBar().setStyleSheet(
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
            self.member_list.horizontalScrollBar().setStyleSheet(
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
        self.member_list.itemDoubleClicked.connect(self._on_member_activated)
        col.addWidget(self.member_list, 2)
        return box

    def refresh_members(self) -> None:
        """重填右栏成员列表；原版那颗「刷新群成员」也是这个动作。"""
        from .group_dialogs import add_member_row, group_member_entries

        self.member_list.clear()
        group = self._current_group()
        if group is None:
            self.member_count_label.setText(tr("成员列表(0/0)"))
            self.column_label.setText("")
            return
        rows = group_member_entries(self.app, group)
        online = sum(1 for e in rows if e["online"])
        self.member_count_label.setText(tr('成员列表({0}/{1})').format(online, len(rows)))
        for entry in rows:
            # 行宽按字宽钉住 ⇒ 底部横向滚动条能拖到行尾的 IP。
            item = add_member_row(self.member_list, entry["text"], entry["ip"])
            # 原版每行左边有一颗黄色小人；自己那行也一样。彩色图标是本版自绘，
            # 不复制原版素材。
            item.setIcon(icons_mod.color_icon("member", 16))
            # ★ 1.9.23（§2.164）：同一台机器多网卡合并成一行后，其余地址放进
            #   悬停提示 —— 界面上仍是原版那种"一行一个 IP"，但信息没丢。
            ips = entry.get("ips") or []
            if len(ips) > 1:
                item.setToolTip("同一台机器的网卡地址：\n" + "\n".join(ips))
        self.column_label.setText(str(group.get("notice") or "").strip())

    def _on_member_activated(self, item) -> None:
        """双击成员 = 和他单聊（原版行为）；自己那行没有对端 IP，忽略。"""
        ip = str(item.data(Qt.UserRole + 1) or "").strip()
        if ip:
            self.chatRequested.emit(ip)

    def _self_name(self) -> str:
        # §2.113：用户名→登录名。以前 `or "我"` 会在昵称留空时凭空冒出个"我"。
        return str(
            getattr(self.app.settings, "display_name", "")
            or getattr(self.app.settings, "user_name", "")
            or "我"
        )

    # ------------------------------------------------------------------
    # 群列表
    # ------------------------------------------------------------------

    def _reload_groups(self) -> None:
        registry = self.app.engine.groups()
        current = self._group_id
        self.group_list.blockSignals(True)
        self.group_list.clear()
        for group in registry:
            item = QListWidgetItem(f"{group['name']}  ({len(group['members'])})")
            item.setData(Qt.UserRole, group["id"])
            self.group_list.addItem(item)
            if group["id"] == current:
                self.group_list.setCurrentItem(item)
        self.group_list.blockSignals(False)
        if not registry:
            self._group_id = ""
            self.title_label.setText(tr("还没有群 —— 点左上「新建」"))
            self.members_btn.setEnabled(False)
            self.message_view.clear_all()
            self.member_list.clear()
            self.member_count_label.setText(tr("成员列表(0/0)"))
            return
        # ★ 1.8.12：成员变了（有人退群 ``0xC8`` / 有人进来 ``0xC6``）时右栏
        #   要跟着变。以前只重建左边群列表，右栏要等用户手点「刷新群成员」，
        #   现象就是"通知已经说某某退群了，成员列表里还挂着"。
        if self._group_id:
            self.refresh_members()

    def _on_group_picked(self) -> None:
        item = self.group_list.currentItem()
        if item is None:
            return
        self._select_group(str(item.data(Qt.UserRole) or ""))

    def _select_group(self, group_id: str) -> None:
        if not group_id:
            return
        # ★ 1.9.16（§2.156）：只有**真的换了群**才清。用户点当前群、或群列表
        #   刷新时重复调到，不该把刚截好还没发的图悄悄清掉（表现为"点发送
        #   什么都没发生"）。同一个群仍照常刷新标题与历史，别把老逻辑丢了。
        if group_id == self._group_id:
            self._refresh_head()
            self.load_history(limit=HISTORY_ON_OPEN)
            return
        # 待发送的截图属于**上一个群**，切群就清掉（免得发错群）
        self._clear_pending_images()
        self._pending_files = []
        edit = getattr(self, "input_edit", None)
        if edit is not None:
            edit.clear()
        self._group_id = group_id
        for row in range(self.group_list.count()):
            item = self.group_list.item(row)
            if item and str(item.data(Qt.UserRole)) == group_id:
                self.group_list.blockSignals(True)
                self.group_list.setCurrentItem(item)
                self.group_list.blockSignals(False)
                break
        self._refresh_head()
        self.load_history(limit=HISTORY_ON_OPEN)

    def _current_group(self) -> Optional[dict]:
        return groups_mod.find(self.app.engine.groups(), self._group_id)

    def select_group(self, group_id: str) -> None:
        """对外的"切到某个群"（主窗从别处调过来时用）。"""
        self._select_group(group_id)

    def _refresh_head(self) -> None:
        group = self._current_group()
        if group is None:
            self.title_label.setText(tr("还没有群"))
            self.notice_label.setText("")
            self.notice_label.hide()
            self.members_btn.setEnabled(False)
            self.setWindowTitle(tr("群聊"))
            return
        members = list(group.get("members") or [])
        online = sum(1 for ip in members if self.app.is_online(ip))
        # ★ 1.8.6：标题照原版 ``ttt - 群(1729995155)``，写在**标题栏**上。
        self.setWindowTitle(
            tr('{0} - 群({1})').format(group['name'], group.get('no') or '')
        )
        self.title_label.setText(
            tr('{0}   {1} 人 · 在线 {2}').format(group['name'], len(members), online)
        )
        # 原版窗体内没有公告行；公告显示到右栏「群栏目」（refresh_members 里做）。
        self.notice_label.setText(str(group.get("notice") or "").strip())
        self.notice_label.hide()
        self.members_btn.setEnabled(True)
        self.refresh_members()

    # ------------------------------------------------------------------
    # 群管理
    # ------------------------------------------------------------------

    def new_group(self) -> None:
        """群聊窗里的「新建」—— 走原版那个 774x550 的完整对话框（§2.85）。

        建完就把本窗切到新群上；**不弹成员框**（原版「新建群」自己就带成员表）。
        """
        group = create_group_via_dialog(
            self.app, self, notify=self.status_label.setText
        )
        if group is None:
            return
        self._group_id = group["id"]
        self._reload_groups()
        self._select_group(group["id"])

    def _self_tag(self) -> str:
        """兼容旧调用点，实际逻辑在模块级 :func:`self_tag`。"""
        return self_tag(self.app)

    def edit_profile(self) -> None:
        """「修改群资料」—— 514x373 两栏，与原版同名字段同位置。"""
        group = self._current_group()
        if group is None:
            self._need_group()
            return
        if not self._ask_identity(group):
            return
        dlg = EditGroupDialog(group, self)
        if dlg.exec() != QDialog.Accepted:
            return
        dlg.apply_to(group, self._self_tag())
        self._persist()
        self._reload_groups()
        self._refresh_head()

    def _ask_identity(self, group: dict) -> bool:
        """原版每次进「修改群资料 / 管理成员」都先问一句身份+密码。

        取证（§2.85）：点工具栏第 1、2 颗图标**都**先弹
        ``请输入群主密码或管理员密码``（285x197，三个单选钮，默认停「成员」）。
        没设密码的群也照弹、空密码直接放行 —— 实测选「群主」+ 空密码点确定，
        原版当场打开「修改群资料」。
        """
        dlg = IdentityDialog(group, self)
        if dlg.exec() != QDialog.Accepted:
            log.info("身份对话框被取消（群=%s）", group.get("name", ""))
            return False
        identity = dlg.identity()
        if not groups_mod.can_edit_profile(group, identity):
            # ★★ 1.9.68（§2.222）：**以前这里静默 return False** ——
            #   身份框默认停在「成员」（§2.85 照原版），用户直接点确定就被挡，
            #   界面上一点提示都没有，表现出来就是"点成员管理/邀请没反应"。
            #   现在把原因说清楚（没设密码的群，选「群主」密码留空即可）。
            log.info("身份校验未通过（identity=%s，群=%s）", identity, group.get("name", ""))
            QMessageBox.information(
                self,
                tr("身份不符"),
                tr("当前选的是「成员」身份，不能管理群成员或修改群资料。\n\n"
                "请选「群主」或「管理员」后再试；\n"
                "这个群如果没设密码，选「群主」、密码留空直接确定即可。"),
            )
            return False
        return True

    def rename_group(self) -> None:
        """旧入口（「改名」按钮）：现在等价于改群资料，保留名字给调用方/测试。"""
        self.edit_profile()

    def delete_group(self) -> None:
        group = self._current_group()
        if group is None:
            self._need_group()
            return
        if QMessageBox.question(
            self, tr("删除群"), tr('删除「{0}」？\n（聊天记录不会删）').format(group['name'])
        ) != QMessageBox.Yes:
            return
        groups_mod.remove(self.app.engine.groups(), group["id"])
        self._persist()
        self._group_id = ""
        self._reload_groups()
        self.message_view.clear_all()
        self.title_label.setText(tr("还没有群"))

    def edit_members(self) -> None:
        """「管理群成员」—— 607x520，右边六个按钮，底部「确定 / 退出」。"""
        group = self._current_group()
        if group is None:
            self._need_group()
            return
        log.info(
            "打开「成员管理」：群=%s（gid=%s），在线 %d 人",
            group.get("name", ""), group.get("wire_gid", ""),
            len(getattr(self.app, "engine", None).service.peers or {})
            if getattr(self.app, "engine", None) else -1,
        )
        if not self._ask_identity(group):
            # ★ 1.9.68（§2.222）：身份校验没过（用户点了取消/身份不对）要留痕 ——
            #   以前这里静默返回，用户看到的就是"点了成员管理没反应"。
            log.info("「成员管理」被身份校验拦下（用户取消或身份不足）")
            return
        dlg = ManageMembersDialog(self.app, group, self)
        if dlg.exec() == QDialog.Accepted:
            self._persist()
            self._reload_groups()
            self._refresh_head()

    def open_group_share(self) -> None:
        """「群共享文件」—— 原版 691x484，6 列表格 + 6 个按钮（§2.85）。

        ★ 1.8.7：清单不再只有本机那几行。群通道（``QUNMSGMARK`` 封套 +
        Blowfish，反汇编 ``FUN_007ff090`` 定案的 ``0x9A``/``0xAC``）会同步
        群里各人的共享条目，打开窗口时先请一次清单，收到的按群号归并到
        ``group["share_entries"]``。详见 §2.93。
        """
        group = self._current_group()
        if group is None:
            self._need_group()
            return
        engine = getattr(self.app, "engine", None)
        if engine is not None and hasattr(engine, "request_group_share"):
            try:
                engine.request_group_share(group["id"])
            except Exception:                   # noqa: BLE001 - 打包版槽异常静默
                log.exception("请求群共享清单失败")
        # ★ 1.8.42：原版「群共享文件」窗是**非模态独立窗** —— 开着它照样能
        #   回到群聊窗说话。以前 ``GroupShareDialog(self, ...).exec()`` 是模态
        #   的，事件循环被拦在这个窗里，用户切不回去（2026-11-16 反馈）。
        #   按 §2.74 的三要素：无 parent / show() 不 exec() / 单例复用。
        dlg = getattr(self, "_group_share_dialog", None)
        if dlg is None:
            dlg = GroupShareDialog(None, group, app=self.app)
            dlg.finished.connect(self._on_group_share_closed)
            self._group_share_dialog = dlg
        else:
            dlg.bind(group)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _on_group_share_closed(self, _result: int = 0) -> None:
        dlg = getattr(self, "_group_share_dialog", None)
        self._group_share_dialog = None
        if dlg is not None:
            dlg.deleteLater()

    # ------------------------------------------------------------------
    # 群菜单（原版菜单资源 326 同名同序，1.7.8）
    # ------------------------------------------------------------------

    def _show_group_menu(self, pos) -> None:
        self._build_group_menu().exec(self.group_list.viewport().mapToGlobal(pos))

    def _build_group_menu(self) -> QMenu:
        """群列表右键菜单。项名照抄原版（菜单资源 326）。

        单独抽出来是为了能测 —— 菜单项顺序本身就是"和原版一不一样"的判据。
        ★ 1.8.7：群日志三项删除，「群消息设置」改成真实可勾选开关，
        不再有「复写版没实现」这类置灰提示。
        """
        group = self._current_group()
        menu = QMenu(self)

        act = menu.addAction(tr("发群组消息"))
        act.setEnabled(group is not None)
        act.triggered.connect(lambda: self.input_edit.setFocus())

        act = menu.addAction(tr("给群组成员发送文件…"))
        act.setEnabled(group is not None)
        act.triggered.connect(self.send_files_to_members)

        act = menu.addAction(tr("修改群组资料…"))
        act.setEnabled(group is not None)
        act.triggered.connect(self.edit_profile)

        act = menu.addAction(tr("成员管理…"))
        act.setEnabled(group is not None)
        act.triggered.connect(self.edit_members)

        sub = menu.addMenu("群消息设置")
        sub.setToolTipsVisible(True)
        # ★ 1.8.7：这里原来挂了 5 条「复写版暂未实现」的置灰 tooltip，
        #   按用户要求把这类提示代码一并删掉。改成**真实可勾选**的开关，
        #   勾选态来自群里存的配置（§2.32 的约定），切换即落盘。
        options = dict((group or {}).get("msg_options") or {})
        for key, text, default in GROUP_MSG_OPTIONS:
            a = sub.addAction(text)
            a.setCheckable(True)
            a.setChecked(bool(options.get(key, default)))
            a.setEnabled(group is not None)
            a.triggered.connect(
                lambda checked, k=key: self._set_group_msg_option(k, checked)
            )

        menu.addSeparator()

        # ★ 1.8.7：群日志 / 群成员日志 / 发布群日志三项**整套删掉**，
        #   连「复写版没有服务器」那种置灰提示一起删 —— 用户明确不要这些功能，
        #   也不要界面上挂一排点了没反应的空壳。群文件共享保留，而且现在
        #   是真能用的入口（清单走群通道同步，§2.93）。
        act = menu.addAction(tr("群文件共享…"))
        act.setEnabled(group is not None)
        act.triggered.connect(self.open_group_share)

        menu.addSeparator()
        act = menu.addAction(tr("退出该群"))
        act.setEnabled(group is not None)
        act.triggered.connect(self.leave_group)
        return menu

    def _set_group_msg_option(self, key: str, checked: bool) -> None:
        """「群消息设置」勾选态落到群配置里（真实配置，不是摆设）。"""
        group = self._current_group()
        if group is None:
            return
        options = dict(group.get("msg_options") or {})
        options[key] = bool(checked)
        group["msg_options"] = options
        self._persist()

    def _send_paths_to_members(self, paths: list[str]) -> tuple[int, int]:
        """把文件逐人发给群成员，返回 ``(发出去的人数, 离线人数)``。

        原版也不替离线成员攒消息，所以离线的直接跳过并如实报数。
        """
        group = self._current_group()
        if group is None:
            self._need_group()
            return 0, 0
        sent = offline = 0
        for ip in list(group.get("members") or []):
            if not self.app.is_online(ip):
                offline += 1
                continue
            self.app.engine.send_files(ip, list(paths))
            sent += 1
        return sent, offline

    def _report_send(self, result: tuple[int, int], count: int) -> None:
        """把「发给了几个人 / 几个人离线」如实写到状态行。"""
        sent, offline = result
        if sent == 0:
            self.status_label.setText(tr("成员都不在线，没发出去"))
        elif offline:
            self.status_label.setText(
                tr('已向 {0} 人发送 {1} 个文件，{2} 人离线').format(sent, count, offline)
            )
        else:
            self.status_label.setText(tr('已向 {0} 人发送 {1} 个文件').format(sent, count))

    def send_files_to_members(self) -> None:
        """「给群组成员发送文件」—— 逐人发，离线的不发（原版也不替它攒）。"""
        paths, _f = QFileDialog.getOpenFileNames(self, tr("给群组成员发送文件"))
        if not paths:
            return
        self._report_send(self._send_paths_to_members(paths), len(paths))

    # ------------------------------------------------------------------
    # 拖放：文件拖进来 = 直接「给群组成员发送文件」（§2.188）
    # ------------------------------------------------------------------

    def _drop_widgets(self) -> tuple:
        """要接住拖放的控件：消息区 / 输入框 **及其 viewport**。

        ``QTextEdit``/``QTextBrowser`` 自己就接拖放，处理方式是把文件 URL
        **当纯文本插进去** —— 用户拖一个文件到输入框上，得到的是一行
        ``file:///C:/...``，看着像"文件被当成文字"。
        """
        picked = []
        for name in ("message_view", "input_edit"):
            widget = getattr(self, name, None)
            # ★★ 1.9.75（§2.229）：**退出时也走这儿** —— 进程结束时 Qt 已经销毁
            #   了 C++ 对象，`widget.viewport()` 会抛
            #   `RuntimeError: Internal C++ object already deleted`，
            #   在 atexit 里没人接 ⇒ 进程以 139（SIGSEGV）退出。
            #   `test_image_context_menu` / `test_image_menu_copy` 两个模块
            #   用例全过、退出码却是 139，就是它。
            if widget is None or not isValid(widget):
                continue
            picked.append(widget)
            try:
                viewport = widget.viewport()
            except RuntimeError:
                continue
            if viewport is not None and isValid(viewport):
                picked.append(viewport)
        return tuple(picked)

    def _filter_file_drop(self, obj, event) -> bool:
        """消息区 / 输入框上的文件拖放 → 交给 :meth:`_drop_paths`。"""
        if obj not in self._drop_widgets():
            return False
        etype = event.type()
        # 先判类型：别的事件没有 mimeData()，直接取会 AttributeError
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

    def dragEnterEvent(self, event) -> None:        # noqa: N802 - Qt 命名
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:         # noqa: N802 - Qt 命名
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event) -> None:             # noqa: N802 - Qt 命名
        self._drop_paths(event)

    def _drop_paths(self, event) -> None:
        """拖进来的文件逐人发给群成员（与「给群组成员发送文件」同一条路）。"""
        paths = paths_from_mime(event.mimeData())
        if not paths:
            return
        event.acceptProposedAction()
        self._report_send(self._send_paths_to_members(paths), len(paths))

    # ------------------------------------------------------------------
    # 格式条：和单聊窗同一个能力集（1.8.9）
    # ------------------------------------------------------------------

    def _pick_font(self) -> None:
        """字体对话框：改**本机输入框**的显示字体。

        群消息只传纯文本 + 一段固定结构的字体标记，改这里不会让对端变字体
        （乱改标记会被原版忽略），所以 tooltip 写明「只影响本机输入框显示」，
        不做没效果的承诺。
        """
        font, ok = QFontDialog.getFont(self.input_edit.font(), self, tr("选择字体"))
        if ok:
            self.input_edit.setFont(font)

    # ------------------------------------------------------------------
    # 截图（原版格式条第 3 颗 + 「隐藏/显示当前窗口」下拉）
    # ------------------------------------------------------------------

    def _build_screenshot_menu(self) -> QMenu:
        """截图按钮右下小箭头拉出来的菜单 —— 与单聊窗**共用**一份实现。

        用户给的原版截图（2026-11-21）：第一项前打勾 ``截图时隐藏当前窗口``，
        第二项 ``截图时显示当前窗口``，两项互斥。勾选态与主窗「个性设置 →
        截图时隐藏当前窗口」、单聊窗截图共用同一个配置
        （``settings.screenshot_hide_window``），改一处三处都对。
        """
        menu = widgets.build_screenshot_menu(
            self, self._screenshot_hide_window(), self._set_screenshot_hide
        )
        self.shot_hide_action = menu.hide_action
        self.shot_show_action = menu.show_action
        self._shot_menu = menu
        return menu

    def _popup_shot_menu(self) -> None:
        """点 ▾ 弹出截图菜单（★ 不挂 ``setMenu``，理由见单聊窗 ``_build_edit_bar``
        里那段注释：Qt 会多画一个系统小三角，还把 14px 图标压到 ~9px）。"""
        widgets.popup_menu_below(self.shot_arrow, getattr(self, "_shot_menu", None))

    def _screenshot_hide_window(self) -> bool:
        """当前配置：截图时要不要先藏窗口。"""
        settings = getattr(self.app, "settings", None)
        return bool(getattr(settings, "screenshot_hide_window", False))

    def _set_screenshot_hide(self, hide: bool) -> None:
        """写回全局设置（主窗 / 单聊窗 / 这里共用同一个开关）。"""
        update = getattr(self.app, "update_settings", None)
        if update is not None:
            update(screenshot_hide_window=bool(hide))
        else:                                  # 测试里的假 app 没有这个口
            setattr(self.app.settings, "screenshot_hide_window", bool(hide))
        # 勾选态跟设置走 —— 两个入口（这里 / 主窗设置页）改哪边都一致
        widgets.sync_screenshot_menu(self._shot_menu, self._screenshot_hide_window())

    def _pick_screenshot(self) -> None:
        """截图：走主窗那套（截完按**文件**发给群成员）。

        群消息协议只支持文字（§2.93），所以截图不能像单聊那样"贴进输入区等
        发送"，只能当文件发 —— 与「发送图片」「发自定义表情」同一条路。
        「隐藏当前窗口」勾上时藏的是**这个群聊窗**（不是主窗），截完自动显示。
        """
        starter = getattr(self.app, "start_screenshot", None)
        if starter is None or not starter(self._queue_screenshot, self, self):
            self.status_label.setText(tr("当前环境不支持截图"))

    def _queue_screenshot(self, path: str) -> None:
        """截图落盘后：**放进入口区的待发送带**，点「发送」才按文件发给群成员。

        ★ 1.9.14（§2.154）用户：`截完图后群聊窗口也出现了，但图片没有出现在
        消息编辑区`。以前这里直接 ``_send_paths_to_members([path])`` —— 截完
        立刻发走，用户既没看到图，也不知道发了。现在与单聊窗一致：先看得见、
        可移除，再自己点发送。

        ``path`` 为空（取消 / 抓屏失败 / 遮罩没能露面）时给一句实话，详细原因
        已由 ``screenshot`` 模块写进 linx.log。
        """
        if not path:
            self.status_label.setText(tr("截图未完成（已取消或抓屏失败，详见日志）"))
            return
        self.add_pending_image(path)

    def add_pending_image(self, path: str) -> None:
        """把一张图**插进输入框**等发送 —— 与单聊窗 ``ChatWindow.add_pending_image``
        完全一样（用户 2026-11-21：`直接照搬单聊窗的截图效果`）。

        只在输入框里显示缩略图 + 记下路径，**不直接发送**；点「发送(S)」时图按
        文件发给群成员（群消息协议只支持文字，§2.93），文字照常走群消息。
        """
        if not path or not os.path.isfile(path):
            self.status_label.setText(tr("图片文件不存在，可能已被清理"))
            return
        self._pending_images.append(path)
        image = QImage(path)
        if not image.isNull():
            # ★ 1.9.57（§2.211）：与单聊窗一致，预览放大到 360 宽
            if image.width() > 360:
                image = image.scaledToWidth(360, Qt.SmoothTransformation)
            cursor = self.input_edit.textCursor()
            cursor.movePosition(QTextCursor.End)
            cursor.insertImage(image)
            cursor.insertText("\n")
        self.input_edit.setFocus()
        self.status_label.setText(tr("图片已放进输入框，点「发送」发给群成员"))

    def pending_image_count(self) -> int:
        return len(self._pending_images)

    def _on_image_pasted(self, path: str) -> None:
        """剪贴板粘来一张图：登记待发队列（缩略图 ``ChatInput`` 已插进输入框）。

        ★ 1.9.31（§2.172）用户：`单聊和群聊都不支持复制粘贴图片发送？`
        群图这条口子只支持**文件**形态（群消息协议只支持文字，§2.93），
        所以粘贴的图和截图一样按文件发给群成员，点「发送(S)」才真发。
        """
        if not path or not os.path.isfile(path):
            self.status_label.setText(tr("粘贴的图片已失效，请重新粘贴"))
            return
        self._pending_images.append(path)
        self.status_label.setText(tr("图片已放进输入框，点「发送」发给群成员"))

    def _on_files_pasted(self, paths: list[str]) -> None:
        """剪贴板粘来文件（非单个图片）：进待发送列表，不写输入框、不立刻发。

        2026-12-19 用户：粘贴文件应进待发送状态，而不是把路径名写进录入框。
        """
        added = 0
        for raw in paths or []:
            path = os.path.normpath(os.path.abspath(str(raw)))
            if not os.path.exists(path):
                continue
            if path in self._pending_files:
                continue
            self._pending_files.append(path)
            added += 1
        if not added:
            return
        self._show_send_hint(
            tr('已加入 {0} 个待发送文件，点「发送」发给群成员').format(
                len(self._pending_files)
            ),
            warn=False,
            quiet=True,
        )

    def _clear_pending_images(self) -> None:
        """发送完 / 换群时把待发送队列清掉（输入框里的图由调用方清）。"""
        self._pending_images = []

    def _pick_image(self) -> None:
        """格式条「图片」：按**文件**发给群成员（工具栏这一颗的口径）。

        ★ 输入框里插进来的截图走 ``send_group_image``（群通道占位 +
          ``0xC0`` 分块，§2.157）；这一颗仍是原版那套"给成员发文件"，
          两条路别混，也别再写"群协议不支持内嵌图"—— 那句话已经不真。
        """
        paths, _ = QFileDialog.getOpenFileNames(
            self, tr("选择要发送的图片"), "",
            "图片 (*.png *.jpg *.jpeg *.gif *.bmp *.webp)",
        )
        if not paths:
            return
        self._report_send(self._send_paths_to_members(paths), len(paths))

    def _pick_emoticon(self) -> None:
        """表情选择器：文字表情插进输入框，图片表情按文件发给群成员。"""
        picker = EmoticonPicker(self)
        picker.picked.connect(self._insert_token)
        picker.facePicked.connect(self._send_face_as_file)
        pos = self.mapToGlobal(self.rect().topLeft())
        picker.move(pos.x() + 40, pos.y() + 90)
        picker.show()

    def _insert_token(self, token: str) -> None:
        # ★ 1.9.42：插位图（正文存报文码），与原版输入框一致（§2.192）。
        self.input_edit.insert_emoticon(token)

    def _send_face_as_file(self, path: str) -> None:
        """图片表情：工具栏这颗按文件发给成员（输入框截图走群图通道）。"""
        if not path:
            return
        self._report_send(self._send_paths_to_members([path]), 1)

    def _import_faces(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, tr("选择要添加的表情图片"), "",
            "图片 (*.gif *.png *.jpg *.jpeg *.bmp *.webp)",
        )
        if not paths:
            return
        added, failed = emo.store().add_faces(paths, 0)
        message = tr('已添加 {0} 个表情。').format(added)
        if failed:
            message += tr(' {0} 个失败!').format(failed)
        QMessageBox.information(self, tr("自定义表情"), message)

    def _copy_all(self) -> None:
        """复制消息区全部文字（和单聊窗那颗一样的动作）。"""
        text = self.message_view.toPlainText().strip()
        if not text:
            self.status_label.setText(tr("消息区是空的"))
            return
        QApplication.clipboard().setText(text)
        self.status_label.setText(tr("已复制消息区全部文字"))

    def _show_full_history(self) -> None:
        """打开**群**聊天记录（非模态独立窗口，§2.74）。"""
        group = self._current_group()
        if group is None:
            self._need_group()
            return
        from .history_viewer import HistoryViewer

        viewer = getattr(self, "_history_viewer", None)
        if viewer is not None and viewer.isVisible():
            viewer.reload()
            viewer.raise_()
            viewer.activateWindow()
            return
        viewer = HistoryViewer(
            self.app,
            groups_mod.group_session_id(group["id"]),
            palette=self.palette,
        )
        viewer.finished.connect(lambda _=0: setattr(self, "_history_viewer", None))
        self._history_viewer = viewer
        viewer.show()

    def _toggle_send_with_enter(self) -> None:
        """最右那颗锁：切换「Enter 直接发送」（默认关 = Enter 只换行，§2.75）。"""
        current = bool(getattr(self.app.settings, "send_with_enter", False))
        self.app.update_settings(send_with_enter=not current)
        self._refresh_lock_button()

    def _refresh_lock_button(self) -> None:
        if not hasattr(self, "format_lock"):
            return
        on = bool(getattr(self.app.settings, "send_with_enter", False))
        # 和单聊窗同一套形态：关＝灰色闭锁，开＝绿色开锁（一眼能看出当前态）。
        self.format_lock.setIcon(
            icons_mod.icon("unlock", "#2e9e4f")
            if on else
            icons_mod.icon("lock", self.palette.text)
        )
        self.format_lock.setToolTip(
            tr("回车发送：已开启（Enter 直接发送，Shift+Enter 换行）。"
            "点击改为：Enter 只换行")
            if on else
            tr("回车发送：已关闭（Enter 只换行；发送请点「发送(S)」或按 Alt+S）。"
            "点击改为 Enter 直接发送")
        )

    def eventFilter(self, obj, event):  # noqa: N802
        """输入框里的 Enter / Alt+S：和单聊窗同一个发送口（§2.75）。

        ``QPlainTextEdit`` 会自己吃掉 Enter（换行），所以必须用事件过滤器拦，
        不能只依赖 ``QDialog.keyPressEvent``。
        """
        if obj is getattr(self, "input_edit", None):
            if event.type() == QEvent.KeyPress:
                key = event.key()
                mods = event.modifiers()
                if key == Qt.Key_S and (mods & Qt.AltModifier):
                    self.send_current()
                    return True
                if (
                    key in (Qt.Key_Return, Qt.Key_Enter)
                    and bool(getattr(self.app.settings, "send_with_enter", False))
                    and not (mods & (Qt.ShiftModifier | Qt.ControlModifier))
                ):
                    self.send_current()
                    return True
        # ★ 1.9.38（§2.188）：文件拖放到消息区/输入框 → 直接逐人发（不是插路径）
        if self._filter_file_drop(obj, event):
            return True
        return super().eventFilter(obj, event)

    def leave_group(self) -> None:
        """「退出该群」—— 先广播 ``0xC8``，再从本地群列表移除（§2.106）。

        ★ 1.8.19：不再只是"本地删一行"。原版的退出会往群里发一条
        ``0xC8`` 通知（``(主机名)(MAC) 离开了此群.``），别人那边才会把
        成员表里你摘掉、并在群里打一行提示。发送是尽力而为：组播通道没起来
        时发不出去，界面上会说实话（"未能通知其他成员"）。

        ★ 1.8.24（§2.112）：核心动作（确认 / 发 0xC8 / 删群 / 落盘）搬到了
        模块级 :func:`leave_group_dialog` —— 主窗右键菜单也要退群，但它**不该
        为此弹一个群聊窗**。这里只负责"窗口侧"的收尾。
        """
        group = self._current_group()
        if group is None:
            return
        ok, notified = leave_group_dialog(self.app, group, self)
        if not ok:
            return
        self._group_id = ""
        self._reload_groups()
        self.message_view.clear_all()
        self.title_label.setText(tr("还没有群"))
        if not notified:
            self.status_label.setText(tr("已退出该群（未能通知其他成员）"))

    def _persist(self) -> None:
        """群表落盘 + 通知界面（实现在模块级 :func:`persist_groups`）。

        提成模块级是为了让"主窗右键退群"这条路径也能落盘 —— 那条路径**没有
        窗口**，拿不到 ``self``（§2.112）。
        """
        persist_groups(self.app)

    def _need_group(self) -> None:
        QMessageBox.information(self, tr("群聊"), tr("先在左边选一个群，或者点「新建」。"))

    # ------------------------------------------------------------------
    # 收发
    # ------------------------------------------------------------------

    def _show_send_hint(
        self, text: str, *, warn: bool = False, quiet: bool = False
    ) -> None:
        """发送结果：写进 ``linx.log``；**只在没全部成功时**浮红字 6 秒。

        ``status_label`` 是 hide() 的（原版底排没有状态文字，§2.149）——
        失败原因必须让用户看见，所以失败仍走浮层。但 1.9.16 加的这块浮层
        在**成功**时也弹一行「截图已发到群（1 张 / 发往 2 个成员）」
        （1.9.17 未改），用户明确要求
        去掉：原版群窗没有这行字，而且图本身已经出现在消息区，再报一遍
        纯属打扰（§2.158）。成功只写日志，便于查证，不占界面。
        """
        self.status_label.setText(text)
        if warn:
            log.warning(tr("群聊发送：%s"), text)
        else:
            log.info("群聊发送：%s", text)
        if quiet and not warn:
            self.send_hint.hide()
            self._hint_timer.stop()
            return
        self.send_hint.setText(text)
        self.send_hint.adjustSize()
        width = min(self.width() - 12, self.send_hint.width())
        self.send_hint.setFixedWidth(max(120, width))
        self.send_hint.adjustSize()
        self.send_hint.move(
            6, max(0, self.height() - _FOOT_HEIGHT - self.send_hint.height() - 4)
        )
        self.send_hint.show()
        self.send_hint.raise_()
        self._hint_timer.start(6000)

    def send_current(self) -> None:
        """点「发送」：文字走群通道组播，截图走群图通道（§2.157）。

        ★ 1.9.16 的两个错误方向一并撤销，都是"偷偷改道"：

        ① 「组播失败 → 逐人 ``send_text``」把群消息**降级成单聊**，
           用户明确收到过「单聊信息」；
        ② 「截图 → 逐人 ``send_image``」是单聊形状，原版群窗没有
           占位槽位 ⇒ 什么都看不到（v162 群窗消息区全空、只剩一行红字）。

        群通道发不出去就**如实报错**，绝不降级。悄悄换条路比失败更难查，
        而且会把"群里说话"变成"给每个人发私聊"，语义完全变了。
        """
        group = self._current_group()
        if group is None:
            self._need_group()
            return
        # 输入框里插入的图片在纯文本里是 U+FFFC 占位符，不能当文字发出去
        # ★ 1.9.42：表情是位图 + ImageAltText，用 serialize_text() 还原成报文码。
        text = self.input_edit.serialize_text().strip()
        images = list(self._pending_images)
        files = list(getattr(self, "_pending_files", []))
        if not text and not images and not files:
            self._show_send_hint("输入是空的，没有可发送的内容", warn=True)
            return

        log.info(
            "群聊发送开始：群=%s 成员=%d 文字=%d字 图片=%d张 文件=%d个",
            group.get("name", ""), len(group.get("members") or []), len(text),
            len(images), len(files),
        )
        notes: list[str] = []
        text_ok = False
        files_ok = True

        if text:
            try:
                sent, _offline = self.app.engine.send_group_message(group["id"], text)
            except Exception:                      # noqa: BLE001 - 槽异常不许静默
                log.exception("群文字组播异常")
                sent = 0
            if sent:
                text_ok = True
                notes.append("已发送到群")
            else:
                notes.append("文字没发出去：群通道不可用（缺少原版群标识或组播未就绪）")

        if files:
            sent_f, _offline_f = self._send_paths_to_members(files)
            if sent_f:
                self._pending_files = []
                notes.append(tr('已发送 {0} 个文件').format(len(files)))
            else:
                files_ok = False
                notes.append(tr("成员都不在线，文件没发出去（仍在待发送列表）"))

        if images:
            # ★★ 1.9.46（§2.199）：**图立刻从输入区摘走，进队列后台发**。
            #   1.9.44 是"发完才清空"，于是 218ms×N 的这十几秒里输入框里
            #   一直挂着那张图，再点发送就被"上一张还在发送"挡回去 ——
            #   用户的感受就是"整个群聊窗没法用了"。
            #   现在摘走 → 用户马上能接着打字说话；发送结果由后台线程回来再报。
            self._clear_pending_images()
            if text and not text_ok:
                # 文字没发出去：必须留在输入框里让用户重试（`_finish_send` 的同一条
                # 纪律）。图的占位符已经从 `_pending_images` 摘走，这里连带把它
                # 从正文里去掉 —— 用「清空 + 把刚才那段文字放回去」实现，
                # 代价是那一刻的表情位图会退回成报文码（例如 `/:)`），
                # 而这个分支本来就只在组播失败时才会走到。
                self.input_edit.clear()
                self.input_edit.setPlainText(text)
            else:
                self.input_edit.clear()
            self._image_queue.append(images)
            if text and not text_ok:
                # 文字没发出去：把它记下来，图发完后一起提示（不许被"截图已发到群"盖掉）
                self._text_retry_note = "；".join(notes) + tr("；未发出的文字已保留在输入框，可重试")
            self._pump_image_queue()
            if notes:
                self._show_send_hint(
                    "；".join(notes)
                    + tr('；{0} 张截图正在后台发送（可继续发消息）').format(len(images)),
                    warn=not text_ok,
                    quiet=text_ok,
                )
            return

        self._finish_send(text, text_ok, notes, had_images=False, files_ok=files_ok)

    def _pump_image_queue(self) -> None:
        """把队列里下一批图交给后台线程（已有在发就直接返回）。

        ★★ 1.9.46（§2.199）：**排队代替拒绝**。同一批图串行发（并发会把两
        张图的分块交织在同一条线上，对端更难拼），但用户随时可以继续发文字、
        继续贴图 —— 队列自然就长起来，界面上只提示"还有几批在等"。
        """
        if self._image_send_busy or not self._image_queue:
            return
        sender = getattr(self.app, "send_group_image", None)
        if sender is None:
            # 老 exe / 测试桩没这个口：如实报错，绝不退回发单聊图片
            log.error("app 没有 send_group_image —— 群图片通道不可用")
            self._image_queue.clear()
            self._show_send_hint("截图没发出去：当前程序不支持群图片通道", warn=True)
            return
        group = self._current_group()
        if group is None:
            self._image_queue.clear()
            self._need_group()
            return
        batch = self._image_queue.pop(0)
        group_id = group["id"]
        self._image_send_busy = True
        waiting = len(self._image_queue)
        self._show_send_hint(
            tr('正在发送 {0} 张截图…').format(len(batch))
            + (tr('（还有 {0} 批在排队）').format(waiting) if waiting else "")
            + "，可以继续发消息",
            warn=False,
            quiet=True,
        )

        def work() -> None:
            ok = 0
            reached: set[str] = set()
            failed: list[str] = []
            with self._image_send_lock:
                for path in batch:
                    try:
                        n, ips = sender(group_id, path)
                        if n:
                            ok += int(n)
                            reached.update(ips or [])
                        else:
                            failed.append(path)
                    except Exception:          # noqa: BLE001 - 后台线程不许炸
                        log.exception("群图片发送失败：path=%s", path)
                        failed.append(path)
            try:
                self.imageSendFinished.emit({
                    "ok": ok,
                    "reached": reached,
                    "failed": failed,
                })
            except RuntimeError:
                # 窗口已经销毁：没人收结果，但消息本身已经落库了
                log.info("群图片发送完成，但群聊窗已关闭（成功 %d 张）", ok)

        threading.Thread(
            target=work, name="linx-group-image-send", daemon=True
        ).start()

    def _on_image_send_finished(self, payload: object) -> None:
        """后台线程发完一批 → 回到主线程报结果，并接着发队列里的下一批。"""
        data = payload if isinstance(payload, dict) else {}
        notes: list[str] = []
        ok = int(data.get("ok") or 0)
        reached = data.get("reached") or set()
        failed = list(data.get("failed") or [])
        self._image_send_busy = False
        text_failed = bool(self._text_retry_note)
        if self._text_retry_note:
            notes.append(self._text_retry_note)
            self._text_retry_note = ""
        if ok:
            notes.append(tr('截图已发到群（{0} 张 / 发往 {1} 个成员）').format(ok, len(reached)))
        if failed:
            # ★ 1.9.46：失败的那几张**放回输入区** —— 用户点一下就能重试。
            #   以前失败就没了，只剩一行红字，图得重新截。
            for path in failed:
                self.add_pending_image(path)
            names = "、".join(os.path.basename(p) for p in failed)
            notes.append(tr('{0} 张没发出去：{1}（已放回输入框，可重试）').format(len(failed), names))
        elif not ok:
            notes.append("截图没发出去：群通道不可用或成员表是空的")
        if notes:
            # 成功只写日志（quiet），**任何一路失败**都要浮红字 —— 原版群窗没有
            # 成功那行字（§2.158），但"文字没发出去"必须看得见。
            bad = bool(failed) or not ok or text_failed
            self._show_send_hint("；".join(notes), warn=bad, quiet=not bad)
        if self._image_queue:
            self._pump_image_queue()

    def wait_pending_image_send(self, timeout: float = 20.0) -> bool:
        """等后台群图发送收尾（含队列排空）；**测试用**，界面不需要。

        信号是队列投递的，所以不能只 ``wait`` 一个 Event —— 必须让事件循环
        转起来把槽跑完，``_image_send_busy`` 才会落地。
        """
        deadline = time.monotonic() + timeout
        while (self._image_send_busy or self._image_queue) and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.005)
        QApplication.processEvents()
        return not self._image_send_busy and not self._image_queue

    def _finish_send(
        self, text: str, text_ok: bool, notes: list[str], *,
        had_images: bool, image_ok: bool = False, files_ok: bool = True,
    ) -> None:
        """收尾：决定清不清输入框、弹不弹红字（成功那句只进状态栏）。"""
        # ★ 只有**每一路都成功**才清空。文字组播失败、图却发出去时若一古脑
        #   clear()，用户那句没发出去的话会凭空消失 —— 1.9.17 探针 C 抓到的
        #   真 bug。部分成功时保留输入框，只把已发出的图从队列摘掉，
        #   免得用户重试时把图再发一遍。
        all_ok = (
            (not text or text_ok) and (not had_images or image_ok) and files_ok
        )
        if all_ok:
            self.input_edit.clear()
            self._clear_pending_images()
        elif image_ok:
            self._clear_pending_images()
            notes.append("未发出的文字已保留在输入框，可重试")
        # ★ 用户「群发截图不要显示这个」指的是**全成功**那句
        #   「截图已发到群（1 张 / 发往 2 个成员）」。部分成功 / 全失败
        #   仍要让用户看见原因，否则又变成"话没发出去却什么都没有"（§2.158）。
        self._show_send_hint("；".join(notes), warn=not all_ok, quiet=all_ok)

    def _peer_label(self, ip: str) -> str:
        peer = self.app.peer(ip)
        return peer.display_name if peer else ip

    def _on_message(self, msg: Message) -> None:
        """只接**当前群**的消息。别的群的由它自己的窗口接（同一时刻只开一个）。"""
        if not groups_mod.is_group_session(msg.peer_ip):
            return
        if groups_mod.group_id_of(msg.peer_ip) != self._group_id:
            return
        group = self._current_group()
        if group and bool((group.get("msg_options") or {}).get("block_all")):
            return                      # 「阻止一切该群的消息」是真开关
        # ★ 1.9.22（§2.163）：0xC0 分块收齐后，引擎会把**同一条**占位消息
        #   再广播一次（这次带上了图片附件）。``append_message`` 见同 uid
        #   直接 return ⇒ 图片块永远补不进来，用户只看到一行接收时间
        #   （v167 真机：「原版发群图片复刻版还是一个接收时间，看不见图」）。
        #   单聊窗 ``ChatWindow.append_message`` 早有这层保护，群聊窗必须对齐。
        if self.message_view.has_uid(msg.uid):
            self.update_message(msg)
            return
        self.message_view.append_message(msg, group["name"] if group else "")

    def update_message(self, msg: Message) -> None:
        """消息内容/状态变化（图片下载完、送达回执）时刷新那一条。

        与 :class:`~linx.ui.chat_window.ChatWindow.update_message` 同一约定：
        ``MessageView.update_message`` 返回 ``False`` 表示文档里没这条消息，
        **要改成追加**，否则这次更新会静默消失。
        """
        if not groups_mod.is_group_session(msg.peer_ip):
            return
        if groups_mod.group_id_of(msg.peer_ip) != self._group_id:
            return
        group = self._current_group()
        if group and bool((group.get("msg_options") or {}).get("block_all")):
            return
        name = group["name"] if group else ""
        if not self.message_view.update_message(msg, name):
            self.message_view.append_message(msg, name)

    # ------------------------------------------------------------------
    # 消息区右键（§2.72 / §2.73，与单聊窗共用 ui/message_menu.py）
    # ------------------------------------------------------------------

    def _message_menu(self, pos) -> None:
        """图片上 → 7 项菜单（含「另存为...」）；其它位置 → 3 项文本菜单。"""
        uid = self.message_view.image_uid_at(pos)
        if uid and self.message_view.image_path(uid):
            show_image_menu(
                self, self.message_view, uid, pos,
                on_clear=self._clear_display,
            )
            return
        show_text_menu(
            self, self.message_view, pos, on_clear=self._clear_display
        )

    def _clear_display(self) -> None:
        """「消空内容」= 只清屏，不删聊天记录（与单聊窗 ``clear_view`` 同义）。"""
        self.message_view.clear_all()

    # ------------------------------------------------------------------
    # 历史
    # ------------------------------------------------------------------

    def load_history(self, limit: int = PAGE_SIZE) -> None:
        """重新渲染最近 ``limit`` 条群消息。

        :param limit: ``0`` = 一条都不渲染（切群/开窗时的默认行为，
            见 :data:`HISTORY_ON_OPEN`）。``0`` 必须在这里短路 ——
            直接把 ``limit=0`` 传给 ``history_messages`` 是"不限条数"，
            反而会把**全部**历史读出来。
        """
        group = self._current_group()
        if group is None:
            return
        self.message_view.clear_all()
        if limit <= 0:
            self.message_view.reload_messages([], group["name"])
            return
        rows = self.app.engine.history_messages(
            groups_mod.group_session_id(group["id"]), limit=limit
        )
        # 用**群名**重放消息头：库里存的 peer_name 是当时的群名，改过名的群
        # 老消息会显示旧群名（那是当时的事实，保留即可），这里只保证空名兜底。
        self.message_view.reload_messages(rows, group["name"])

    def append_system(self, text: str) -> None:
        self.message_view.append_system(text)
