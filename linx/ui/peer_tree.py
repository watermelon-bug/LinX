"""好友列表。

对应飞秋主窗口中间那一栏，包含它全部的能力：

  * 分组折叠/展开（原版是树控件：组名 + 绿色对勾，这里保持一致）
  * 实时搜索（匹配用户名/主机名/登录名/签名/备注/IP）
  * 排序（用户名/主机名/登录名/组名/IP —— 原版"排序"菜单）
  * 未读数角标
  * 右键菜单：发送消息 / 发送文件 / 窗口抖动 / 查看聊天记录 / 修改备注 / 移出列表
  * 拖放文件即发送

成员条目的两行照原版：第一行 ``昵称 (主机名)``，第二行 ``IP``。
（原版第二行就是 IP，签名放在悬停提示里 —— 这样列表更干净，
且同一网段的机器看 IP 比看签名有用。）
"""

from __future__ import annotations

import html
from typing import Iterable, Optional

from PySide6.QtCore import QPoint, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QAction,
    QBrush,
    QColor,
    QDragEnterEvent,
    QDropEvent,
    QIcon,
    QLinearGradient,
    QPainter,
    QPalette,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..model.peer import Peer
from ..protocol.constants import ABSENCE_STATES
from . import icons
from . import theme
from .theme import Palette, absence_color
from .widgets import InitialsAvatar, StatusDot, paths_from_mime
from ..i18n import tr, TrTable

_PEER_ROLE = Qt.UserRole + 1
_IS_GROUP_ROLE = Qt.UserRole + 2
_IP_ROLE = Qt.UserRole + 3
_TOP_ROLE = Qt.UserRole + 4
"""固定顶层节点（我的好友 / 自己 / 黑名单）—— §2.17 照原版"""
_SELF_ROLE = Qt.UserRole + 5
"""那一行是"你自己"（双击改资料，不开自聊）"""

#: 原版三个固定顶层节点的名字（§2.17 从虚机原版实测）
_FRIENDS_ROOT = tr("我的好友")
_UNGROUPED_LABEL = tr("对方未分组好友")
_SELF_LABEL = tr("自己")
_BLOCKED_LABEL = tr("黑名单")
#: 「对方未分组好友」的文字色 —— 原版实测是**青色 #007aa2**，
#: 和其余分组的纯蓝 #0000ff 明确不同（§2.18 逐像素取样）。
_UNGROUPED_FG = "#007aa2"

SORT_OPTIONS = TrTable([
    ("name", tr("用户名")),
    ("host", tr("主机名")),
    ("login", tr("登录名")),
    ("group", tr("组名")),
    ("ip", tr("IP 地址")),
])

#: 好友树底色的横向渐变停靠点（§2.18 从**本机原版**逐像素采样空白行：
#: 客户区 x3 = `#ffffff`、x110 = `#edf8fd`、x205 = `#daf3fa`，纵向完全不变）。
#: §2.34：不再写死采样值 —— 改成按当前皮肤 `list_bg` 派生的深浅渐变，
#: 切皮肤时这条跟着换（原先写死导致"列表区还是原版浅蓝绿"）。
def tree_bg_stops(palette) -> tuple[tuple[float, str], ...]:
    from .theme import _shade, mix_color

    base = palette.list_bg
    # Apple 格局：纯平表面（Apple 的列表就是一块均匀的卡片，不做横向渐变）
    if getattr(palette, "is_apple", False):
        return ((0.0, base), (0.535, base), (1.0, base))
    # §2.111：原版格局下，列表底色是**白 → 主色浅调**的横向渐变
    # （逐像素 x3 #ffffff → x110 #edf8fd → x205 #daf3fa）。
    # 光调亮度只会得到一片灰白（modern 就是这么做的），必须往主色混。
    if getattr(palette, "is_classic", False):
        return (
            (0.0, base),
            (0.535, mix_color(base, palette.primary_light, 0.55)),
            (1.0, palette.primary_light),
        )
    mid = _shade(base, -0.02 if not palette.dark else 0.02)
    end = _shade(base, -0.06 if not palette.dark else 0.05)
    return ((0.0, base), (0.535, mid), (1.0, end))


def tree_gradient(palette) -> str:
    return "qlineargradient(x1:0, y1:0, x2:1, y2:0, " + ", ".join(
        f"stop:{pos} {color}" for pos, color in tree_bg_stops(palette)
    ) + ")"


#: 好友列表左右那两条 **1px 边线**（原版实测是恒定薄荷绿；§2.34 改走皮肤边框色）。
def tree_edge(palette) -> str:
    # Apple 格局：列表直接坐在白色表面上，不要左右边线
    if getattr(palette, "is_apple", False):
        return "transparent"
    # §2.111：原版那两条是**主色系中间调**（#89e8c8），不是中性灰。
    return palette.sep_c if getattr(palette, "is_classic", False) else palette.border


def _apple_chevron_icon(expanded: bool, color: str) -> QIcon:
    """Apple 格局的分组展开指示：细线条 chevron（替代原版的绿圆盘对勾）。"""
    pm = QPixmap(16, 16)
    pm.fill(Qt.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.Antialiasing, True)
    pen = QPen(QColor(color))
    pen.setWidthF(1.7)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    painter.setPen(pen)
    if expanded:
        painter.drawPolyline([
            QPointF(4.0, 6.0), QPointF(8.0, 10.0), QPointF(12.0, 6.0)
        ])
    else:
        painter.drawPolyline([
            QPointF(6.0, 4.0), QPointF(10.0, 8.0), QPointF(6.0, 12.0)
        ])
    painter.end()
    return QIcon(pm)


class PeerRowWidget(QWidget):
    """一个好友条目：头像 + 名字(主机) + IP + 状态灯 + 未读角标。"""

    def __init__(self, peer: Peer, palette: Palette, online: bool,
                 parent: Optional[QWidget] = None, *, show_version: bool = False):
        super().__init__(parent)
        self.peer = peer
        self.palette = palette
        self.online = online
        self.typing = False
        #: 「好友列表中暂时显示对方版本号」——开着时第二行会缀上 ``v<版本>``
        self.show_version = show_version

        layout = QHBoxLayout(self)
        # 这一条是"联系人相对分组再缩进"的量。§2.20 用本机 1:1 素材重新量：
        # 分组圆盘最左墨迹在客户区 x4，联系人小人的橙色墨迹在 x8（宽 20）。
        # 实测标定：本值每 +1，小人整体右移 1px（7 → x14、3 → x10），
        # 所以取 **5** 才落在 x12..24（原版实测值）。
        # ★ 数值和 `QTreeWidget#peerTree::item > padding-left` 是**绑在一起**的：
        #   那边从 4px 改成 0px（分组圆盘整体左移 4px 才对得上原版），
        #   这边就要同步 -2（7 → 5），否则联系人会整体右移 2px。
        # ★ 右边距/spacing 各让 1px（6→3、5→4）：§2.61 把非 Windows 的基准字号
        #   提到 10pt 之后，`本机用户(PC-DEV)` 这种长主机名会**顶到
        #   视口右边缘把 `)` 截掉**（Linux 渲染实测）。省下 4px 后一行刚好放得下，
        #   左侧头像位置几乎不动（5→4 只左移 1px，仍落在原版 x12 一带）。
        # Apple 格局：列表行左右各留 8px、头像与文字间距 8px（iOS 列表的内缩）。
        if getattr(palette, "is_apple", False):
            layout.setContentsMargins(8, 0, 8, 0)
            layout.setSpacing(8)
        else:
            layout.setContentsMargins(4, 0, 3, 0)
            layout.setSpacing(4)

        # §2.20：改用原版抠出来的 `peer-avatar`（21×25，客户区 x7..27 / y252..274）。
        # 自绘的 person 样式画出来只有 16×11 —— 原版那颗是 20×20 的实心小人，
        # 自绘版"头小肩窄"，整棵树远看就是一片偏小的橙色点。位图按原始尺寸贴，
        # 所以这里的 22 只在没有资源时（回退自绘）才生效。
        self.avatar = InitialsAvatar(
            peer.display_name, 22, bitmap_name="peer-avatar"
        )
        layout.addWidget(self.avatar, 0, Qt.AlignVCenter)

        text_box = QVBoxLayout()
        text_box.setContentsMargins(0, 0, 0, 0)
        text_box.setSpacing(0)

        self.name_label = QLabel()
        self.name_label.setTextFormat(Qt.RichText)
        text_box.addWidget(self.name_label)

        self.sub_label = QLabel()
        self.sub_label.setTextFormat(Qt.RichText)
        text_box.addWidget(self.sub_label)

        layout.addLayout(text_box, 1)

        self.badge = QLabel()
        self.badge.setAlignment(Qt.AlignCenter)
        self.badge.hide()
        layout.addWidget(self.badge, 0, Qt.AlignVCenter)

        # 原版联系人行右侧**没有**状态圆点 —— 在线与否是靠名字颜色表达的
        # （在线深蓝粗体 / 离线灰）。留一个点既占宽度又不像原版，去掉；
        # 对象仍然建出来并保持更新，只是**不放进布局**（set_state 调用点不用改）。
        self.dot = StatusDot(size=9)
        self.dot.hide()

        self.refresh(online, peer)

    def refresh(self, online: bool, peer: Peer) -> None:
        self.peer = peer
        self.online = online
        p = self.palette

        name = html.escape(peer.display_name)
        # §2.61：原版**名字和括号之间没有空格** —— 8 倍放大逐像素看
        # `haha(PC-PEER)` 里 `a` 的右边缘直接贴着 `(`。我们以前写成
        # `f"({host})"` 的带空格版，行宽比原版多 6px，长主机名更容易撞到右边。
        host = f"({html.escape(peer.host)})" if peer.host else ""
        # §2.61：原版联系人名是**常规字重**，不是粗体 —— 同一张图 8 倍放大，
        # 分组标题「我的好友 (0)」笔画 2px（粗体），下面联系人那行拉丁字母
        # 只有 1px（常规）。我们以前在线时加 `font-weight:700`，整棵树看起来
        # 比原版"厚重"一整圈（用户反馈"又小又丑"的一半来源）。
        # 现在**在线/离线都只靠颜色区分**，字重恒定 400。
        color = p.peer_fg_c if online else p.text_muted
        if p.is_apple and host:
            # Apple 格局：主机名降一级（次要文字色），名字本身才是主角
            self.name_label.setText(
                f'<span style="color:{color}">{name}</span>'
                f'<span style="color:{p.peer_sub_fg_c}">{host}</span>'
            )
        else:
            self.name_label.setText(f'<span style="color:{color}">{name}{host}</span>')

        # 第二行：原版就是 IP（灰蓝 #88a0c0）；状态信息缀在后面，正在输入优先
        if self.typing:
            sub = "正在输入…"
        elif not online:
            sub = tr('{0} · 离线').format(peer.ip)
        elif peer.absence:
            sub = f"{peer.ip} · {ABSENCE_STATES.get(peer.absence, '离开')}"
        else:
            sub = peer.ip
        # 「好友列表中暂时显示对方版本号」（原版右键菜单最后一项）
        if self.show_version and peer.version:
            sub = f"{sub} · v{peer.version}"
        sub_pt = 9 if p.is_apple else 8
        self.sub_label.setText(
            f'<span style="color:{p.peer_sub_fg_c};font-size:{sub_pt}pt">{html.escape(sub)}</span>'
        )

        self.dot.set_state(
            online,
            peer.absence,
            tr(ABSENCE_STATES.get(peer.absence, "在线")) if online else tr("离线"),
        )

        tips = [
            tr('用户名：{0}').format(peer.name or '-'),
            tr('主机名：{0}').format(peer.host or '-'),
            tr('登录名：{0}').format(peer.login_name or '-'),
            tr('分组：{0}').format(peer.group or '我的好友'),
            f"IP：{peer.ip}",
            tr('状态：{0}').format(ABSENCE_STATES.get(peer.absence, '在线') if online else tr('离线')),
        ]
        if peer.signature:
            tips.append(tr('签名：{0}').format(peer.signature))
        if peer.note:
            tips.append(tr('备注：{0}').format(peer.note))
        if peer.version:
            tips.append(tr('版本：{0}').format(peer.version))
        self.setToolTip("\n".join(tips))

    def set_unread(self, count: int) -> None:
        if count <= 0:
            self.badge.hide()
            return
        text = "99+" if count > 99 else str(count)
        self.badge.setText(text)
        weight = "font-weight:600;" if self.palette.is_apple else ""
        self.badge.setStyleSheet(
            f"background-color:{self.palette.accent};color:#ffffff;"
            f"border-radius:8px;font-size:8pt;padding:1px 5px;{weight}"
        )
        self.badge.show()

    def set_typing(self, typing: bool) -> None:
        self.typing = typing
        self.refresh(self.online, self.peer)


class PeerTree(QWidget):
    """好友列表控件。"""

    chatRequested = Signal(str)
    sendFileRequested = Signal(str)
    sendFolderRequested = Signal(str)
    """发送文件夹（原版右键菜单第 3 项，选目录而不是选文件）"""
    knockRequested = Signal(str)
    historyRequested = Signal(str)
    noteEditRequested = Signal(str)
    removeRequested = Signal(str)
    removeAllOfflineRequested = Signal()
    refreshRequested = Signal()
    sortChanged = Signal(str)
    dropFilesOnPeer = Signal(str, list)
    """拖放文件到某个好友：(ip, [路径])"""

    # ---- §2.17 照原版右键菜单新增的接线 ----
    selfProfileRequested = Signal()
    """「查看更改用户名及用户资料」：改我自己的资料（双击自己已改成开自聊窗，§2.187）"""
    profileRequested = Signal(str)
    """「查看更改用户名及用户资料」"""
    diagnoseRequested = Signal(str)
    """「诊断对方在线状态」"""
    shareRequested = Signal(str)
    """「查看他的共享文件…」：(ip) —— 打开文件共享窗并选中他（§2.83）"""
    moveToGroupRequested = Signal(str, str)
    """「把好友移动到组…」/「新建组…」：(ip, 组名；空串 = 移回"我的好友")"""
    newGroupRequested = Signal(str)
    """「新建组…」：(ip，要把哪个好友放进去；空串 = 只建组)"""
    renameGroupRequested = Signal(str)
    """「修改组名…」"""
    autoGroupToggled = Signal(bool)
    """「我的好友组下成员自动分组」"""
    showVersionToggled = Signal(bool)
    """「好友列表中暂时显示对方版本号」"""
    addSubnetRequested = Signal()
    """「增加其他网段好友…」"""
    settingsRequested = Signal()
    """「个人及系统设置…」"""
    skinChangeRequested = Signal(str)
    """「风格设置 ▸」里选了一套内置皮肤（skin key）"""
    skinPackageExportRequested = Signal()
    """「皮肤颜色设置 ▸ → 导出皮肤包…」"""
    skinPackageImportRequested = Signal()
    """「皮肤颜色设置 ▸ → 导入皮肤包…」"""
    compactProfileToggled = Signal(bool)
    """「显示清爽资料」勾选切换（空白菜单「界面设置 ▸」/「显示清爽资料 ▸」）"""
    recentContactsRequested = Signal()
    """「最近联系人 ▸ → 打开最近联系人列表」"""

    def __init__(
        self,
        palette: Palette,
        parent: Optional[QWidget] = None,
        *,
        show_search: bool = True,
    ):
        super().__init__(parent)
        self.palette = palette
        self.sort_by = "name"
        self._keyword = ""
        self._rows: dict[str, PeerRowWidget] = {}
        self._unread: dict[str, int] = {}
        self._typing: set[str] = set()
        self._self_ip: str = ""
        #: 右键菜单里那两个勾选项的当前状态（主窗口用 set_view_flags 同步）
        self._auto_group: bool = True
        self._show_version: bool = False
        #: 当前皮肤 key（「风格设置 ▸」的勾选态；主窗口 apply_theme 时同步）
        self._current_skin: str = "linx"
        #: 「最近联系人 ▸」的数据源：主窗口注入，返回 ``[(ip, 显示名), …]``
        self.recent_provider = lambda: []
        #: 「显示清爽资料」勾选动作（空白菜单里建的那份，set_view_flags 同步用）
        self._compact_actions: list[QAction] = []
        #: 「显示清爽资料」当前值 —— 菜单每次重建，勾选态必须从**真实配置**
        #: 出发，否则用户勾上之后菜单一重建又显示未勾选，再点一次想恢复
        #: 反而又触发一次开启（§2.33 用户实测"主界面变样了关不回去"）
        self._compact_profile: bool = False
        self.setAcceptDrops(True)

        root = QVBoxLayout(self)
        # 原版树是**紧贴**图标行下沿开始的（§2.19 逐像素复核：图标行
        # y126..157 → y158 一条 1px `#89e8c8` 分隔线 → y159 起是列表第一行）。
        # 那条分隔线由树自己的 `border-top` 画，所以这里边距写 0，
        # 否则整棵树会再下移 1px、分隔线颜色也不对。
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 搜索框默认归本控件管；``show_search=False`` 时留给主窗口放进它自己的
        # 布局（原版主窗口里搜索框在工具行上方，横跨整个窗口宽度）。
        # 注意 parent 已经给了 self —— 否则它会变成一个顶层窗口闪现一下。
        self.search = QLineEdit(self)
        self.search.setPlaceholderText(tr("搜索好友…"))
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._on_search)
        if show_search:
            root.addWidget(self.search)

        self.tree = QTreeWidget()
        self.tree.setObjectName("peerTree")
        self.tree.setHeaderHidden(True)
        # 原版分组前面是绿色圆盘、没有展开箭头；这里去掉箭头，
        # 用"▼ = 展开 / ▶ = 折叠"来表达状态（见 _style_group_icon）。
        self.tree.setRootIsDecorated(False)
        # ★ 原版是**扁平渲染**：子分组和顶层分组左对齐，缩进**不递进**
        #   （§2.18 判决实验：折叠「我的好友」时「对方未分组好友」一起消失，
        #   说明它是子分组；但渲染上两者都在 x4，看不出层级）。
        #   所以 indentation=0，联系人那一层的缩进改由 PeerRowWidget 的
        #  左外边距提供。
        self.tree.setIndentation(theme.tree_metric("indent"))
        # 原版分组圆盘本体是 **13×13** 的位图（客户区 x4..16，§2.20 本机 1:1 实测），
        # 但位图**故意做成 13×18**（= 分组行高，圆盘贴在位图顶部）：QTreeWidget 会把
        # 图标在行内垂直居中，18px 图标放进 18px 行 ⇒ 偏移 0 ⇒ 圆盘顶正好落在行顶，
        # 与原版"距行顶 1px"只差 1px。若按 13×13 贴，居中会额外下推 2.5px，
        # 整棵树的圆盘就整体偏低 3px（9 倍放大对比一眼看得出）。
        # ★ 改这里的尺寸必须同步改 `group-disc-*.png` 的画布高度，两边是一体的。
        self.tree.setIconSize(QSize(13, 18))
        self.tree.setAnimated(True)
        # ★ 必须是 False —— True 时 Qt 拿第 0 行的高度当**所有行**的高度，
        #   分组行（18px）和联系人行（32px）就会被拉成一样高（踩过）。
        self.tree.setUniformRowHeights(False)

        #: 上一轮 populate 里出现过的分组名。用来区分"用户主动折叠的"和
        #: "这一轮才第一次出现的新分组" —— 后者必须默认展开（见 populate 里
        #: 关于 `collapsed` 的注释）。
        self._known_groups: set[str] = set()
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._show_context_menu)
        self.tree.itemDoubleClicked.connect(self._on_double_click)
        self.tree.itemExpanded.connect(self._style_group_icon)
        self.tree.itemCollapsed.connect(self._style_group_icon)
        self.tree.currentItemChanged.connect(lambda *_: self._emit_selection())
        root.addWidget(self.tree, 1)
        self._apply_tree_bg()

        #: 当前监听端口，只用于"一个人都没发现"时的提示文案。
        #:
        #: 为什么要专门提端口：飞秋生态全部用 **2425**。本程序一旦监听别的端口
        #: （冒烟测试的 `--port 32999`、或者用户手工改过设置），它就**既收不到
        #: 别人的上线广播、别人也收不到它的** —— 症状是"在线数 0"，
        #: 而原来的提示只会让人去查防火墙，一点线索都没有。真实踩过一次。
        self._listen_port = 0

        self.empty_hint = QLabel("")
        self.empty_hint.setAlignment(Qt.AlignCenter)
        self.empty_hint.setWordWrap(True)
        self.empty_hint.setStyleSheet(f"color:{palette.text_muted};")
        root.addWidget(self.empty_hint)
        self.empty_hint.hide()
        self._update_empty_hint()

    def set_listen_port(self, port: int) -> None:
        """记住当前监听端口并刷新空列表提示（端口不是 2425 时要额外提醒）。"""
        self._listen_port = int(port or 0)
        self._update_empty_hint()

    def _update_empty_hint(self) -> None:
        lines = [tr("暂时没有发现局域网内的其他用户。")]
        if self._listen_port and self._listen_port != 2425:
            lines.append(
                tr('注意：当前监听端口 {0}，而对端默认用 2425 —— 端口不同就互相看不见。').format(self._listen_port)
            )
            lines.append(tr("要跟对端互通，请把端口改回 2425；本机同时开着原版时才需要换端口。"))
        else:
            lines.append(tr("点「刷新」重新广播上线，或检查防火墙是否放行 UDP 2425。"))
        self.empty_hint.setText("\n".join(lines))

    # ------------------------------------------------------------------
    # 数据填充
    # ------------------------------------------------------------------

    def populate(
        self,
        groups: Iterable[tuple[str, list[Peer]]],
        online_ips: set[str],
        *,
        self_peer: Optional[Peer] = None,
        blocked_peers: Iterable[Peer] = (),
    ) -> None:
        """按原版的三级结构重建整棵树（§2.17 逐像素核对虚机原版）。

        ::

            ▼ 我的好友 (n)          ← 固定顶层节点；n = 子分组数 + 直接子好友数
               ▼ PC (n)             ← 对端自己声明的"组名"（或本地视图分组）
                  橙色小人  名字(主机)
                            IP
            ▼ 自己 (1)              ← 固定节点，下面就是你自己
            ▼ 黑名单 (0)            ← 固定节点

        原版实测：``我的好友`` 括号里的数字是它下面**有几个子分组**；没有声明
        组名的好友直接挂在它下面（``discovery.grouped()`` 用 "我的好友" 兜底），
        所以两种子项都算进这个数字里。

        重建会丢失展开状态，因此先记录再恢复——否则每次有人上线，
        用户展开的分组就全部折叠了，体验很差。
        """
        expanded = self._expanded_groups()
        selected = self.selected_ip()
        self._self_ip = self_peer.ip if self_peer is not None else ""

        # ---- 展开状态：只记"用户主动折叠过谁"，其余一律默认展开 ----
        #
        # ★ 这里以前写的是 `name in expanded or not expanded` —— 看着没问题，
        #   实际有个很隐蔽的 bug：判据是"**整个** expanded 集合是不是空的"，
        #   而「自己」「黑名单」这两个固定节点在第一轮 populate（空树）时就已经
        #   被展开并留在 expanded 里了。于是从第二轮起 `not expanded` 恒为 False，
        #   **所有真实分组都变成"没在 expanded 里 ⇒ 折叠"** ——
        #   表现就是"随便有个人上线，用户展开的分组全被折回去"，而
        #   下面那句 docstring 想要的恰恰是不要这样。
        #   改成记"折叠集合"：没见过的新分组名天然是展开的，只有当年确实被
        #   用户点折叠过的名字才会被折上。
        collapsed = {name for name in self._known_groups if name not in expanded}

        self.tree.blockSignals(True)
        self.tree.clear()
        self._rows.clear()

        # "我的好友" 这一桶是**直接子好友**；其余桶才是子分组
        direct: list[Peer] = []
        subgroups: list[tuple[str, list[Peer]]] = []
        for name, peers in groups:
            if not peers:
                continue
            if name == _FRIENDS_ROOT:
                direct.extend(peers)
            else:
                subgroups.append((name, peers))

        total_friends = len(direct) + sum(len(peers) for _, peers in subgroups)

        # §2.18 **判决实验**实测：没声明组名的好友**不是**直挂「我的好友」，
        # 而是挂在一个自动生成的子分组「对方未分组好友」下面
        # （点「我的好友」的 ▼ 折叠时，它会连同里面的好友一起消失）。
        # 于是：
        #     我的好友 (n)          n = 子分组个数（含这个自动分组）
        #       ├ 对方未分组好友 (m)  ← 青色 #007aa2，与纯蓝分组区分开
        #       └ <对端声明的组名> (m)
        subgroup_count = len(subgroups) + (1 if direct else 0)
        root = self._group_item(tr(_FRIENDS_ROOT), subgroup_count, top=True)
        if direct:
            ungrouped = self._group_item(
                tr(_UNGROUPED_LABEL), len(direct), parent=root, fg=_UNGROUPED_FG
            )
            for peer in direct:
                self._peer_item(ungrouped, peer, online_ips)
            ungrouped.setExpanded(_UNGROUPED_LABEL not in collapsed)
            self._style_group_icon(ungrouped)
        for name, peers in subgroups:
            sub = self._group_item(name, len(peers), parent=root)
            for peer in peers:
                self._peer_item(sub, peer, online_ips)
            sub.setExpanded(name not in collapsed)
            self._style_group_icon(sub)
        root.setExpanded(_FRIENDS_ROOT not in collapsed)
        # ★ populate 期间 QTreeWidget 的信号是 block 的（本函数末尾才
        #   blockSignals(False)），所以 `itemExpanded` / `itemCollapsed`
        #   根本不会回调 —— 每个 setExpanded 之后都得**自己刷一次**图标，
        #   否则展开着分组也顶着"折叠 ▶"（§2.20 才发现：自绘时代它就在，
        #   只是当时图标小、看不清朝向）。
        self._style_group_icon(root)

        # 自己 —— 原版有独立的一个固定节点，展开就是你自己那一行
        self_node = self._group_item(
            tr(_SELF_LABEL), 1 if self_peer is not None else 0, top=True
        )
        if self_peer is not None:
            self._peer_item(self_node, self_peer, {self_peer.ip}, is_self=True)
        self_node.setExpanded(_SELF_LABEL not in collapsed)
        self._style_group_icon(self_node)

        # 黑名单 —— 复写版目前没有屏蔽功能，永远显示 (0)
        blocked = list(blocked_peers)
        blocked_node = self._group_item(tr(_BLOCKED_LABEL), len(blocked), top=True)
        for peer in blocked:
            self._peer_item(blocked_node, peer, online_ips)
        blocked_node.setExpanded(_BLOCKED_LABEL not in collapsed)
        self._style_group_icon(blocked_node)

        # 记下这一轮出现过的分组名，供下一轮判断"哪些是用户主动折叠的"。
        # （「对方未分组好友」只有真有直挂好友时才建，所以也按条件记。）
        known = {_FRIENDS_ROOT, _SELF_LABEL, _BLOCKED_LABEL}
        known |= {name for name, _ in subgroups}
        if direct:
            known.add(_UNGROUPED_LABEL)
        self._known_groups = known

        self.tree.blockSignals(False)
        self._apply_search()
        self._restore_selection(selected)
        # 空列表提示看的是"有没有好友"，不是"树是不是空的"——
        # 现在树里永远有 我的好友/自己/黑名单 三个固定节点。
        self.empty_hint.setVisible(total_friends == 0)

    def _group_item(
        self,
        name: str,
        count: int,
        *,
        parent: Optional[QTreeWidgetItem] = None,
        top: bool = False,
        fg: Optional[str] = None,
    ) -> QTreeWidgetItem:
        """造一个分组行（原版是"组名 (数量)"的粗体）。

        ``fg`` 不给时用皮肤里的 ``group_fg_c``（纯蓝）；给值就按字面颜色
        （「对方未分组好友」是青色 #007aa2，见 §2.18）。
        """
        item = QTreeWidgetItem(parent) if parent is not None else QTreeWidgetItem(self.tree)
        item.setData(0, _IS_GROUP_ROLE, True)
        item.setData(0, _TOP_ROLE, bool(top))
        item.setData(0, _PEER_ROLE, name)
        # 原版是"组名 (数量)"，**中间只有一个空格**（§2.19 放大对比：两个空格
        # 时"友"和"("之间明显拉开，一眼能看出不一样）。
        item.setText(0, f"{name} ({count})")
        font = item.font(0)
        font.setBold(True)
        if self.palette.is_apple:
            # Apple 格局：分组标题是"小节标题"——小一号的次要灰，不抢联系人
            if font.pointSizeF() > 0:
                font.setPointSizeF(max(7.5, font.pointSizeF() - 1.0))
            item.setFont(0, font)
            item.setForeground(0, QColor(self.palette.text_muted))
        else:
            item.setFont(0, font)
            # 原版分组标题是**纯蓝粗体**（取样 #0000f8，§2.15）
            item.setForeground(0, QColor(fg) if fg else self.palette.qcolor("group_fg_c"))
        item.setFlags(Qt.ItemIsEnabled)
        item.setToolTip(0, tr('{0} — {1} 项\n双击可折叠 / 展开').format(name, count))
        # 原版分组行只有 **18px** 高（联系人行 32px）—— 见 §2.18 实测
        item.setSizeHint(0, self._group_size_hint())
        self._style_group_icon(item)
        return item

    def _peer_item(
        self,
        parent: QTreeWidgetItem,
        peer: Peer,
        online_ips: set[str],
        *,
        is_self: bool = False,
    ) -> QTreeWidgetItem:
        """造一个好友行（两行：``名字(主机)`` + ``IP``）。"""
        child = QTreeWidgetItem(parent)
        child.setData(0, _PEER_ROLE, peer.display_name)
        child.setData(0, _IP_ROLE, peer.ip)
        child.setData(0, _IS_GROUP_ROLE, False)
        child.setData(0, _TOP_ROLE, False)
        child.setData(0, _SELF_ROLE, bool(is_self))
        child.setSizeHint(0, self._row_size_hint())

        online = is_self or (peer.ip in online_ips)
        row = PeerRowWidget(peer, self.palette, online, show_version=self._show_version)
        row.set_unread(self._unread.get(peer.ip, 0))
        row.set_typing(peer.ip in self._typing)
        if is_self:
            row.setToolTip(tr("这是你自己 —— 双击打开「和自己对话」（改用户名在右键菜单里）"))
        # 名字栏宽度有限，压一下以免撑开横向滚动条
        child.setText(0, "")
        self.tree.setItemWidget(child, 0, row)
        self._rows[peer.ip] = row
        return child

    def _style_group_icon(self, item: Optional[QTreeWidgetItem]) -> None:
        """分组图标：绿色圆盘 + 白色三角（展开朝下 / 折叠朝右）。

        §2.20 定案：**不再自绘**。原版那是一张 13×13 的位图皮肤，盘里的白三角
        宽 7 / 高 4；自绘版同样逻辑、同样配色，但 QIcon 缩到 12px 后白三角只剩
        3×3（抗锯齿把边缘吃光了），只有原版一半大 —— 9 倍放大并排才看出来。
        现在直接贴从本机原版抠出来的位图，逐像素一致。自绘留作没有资源时的回退。
        """
        if item is None or not item.data(0, _IS_GROUP_ROLE):
            return
        expanded = item.isExpanded()
        if self.palette.is_apple:
            item.setIcon(0, _apple_chevron_icon(expanded, self.palette.text_muted))
            return
        bitmap = "group-disc-down" if expanded else "group-disc-right"
        icon = icons.bitmap_icon(bitmap)
        if icon.isNull():
            icon = icons.icon(
                "group-down" if expanded else "group-right",
                "#3fae1d",
            )
        item.setIcon(0, icon)

    def _row_size_hint(self) -> QSize:
        # 两行文字（名字(主机) + IP）。
        # §2.19 逐像素复核：原版整棵树是**18px 的网格**，分组行占 1 格、
        # 联系人行占 **2 格 = 36px**（「对方未分组好友」180 → 联系人 198 →
        # 「自己」234，正好 18/18/36）。写 32px 时每过一个联系人就会
        # 累积少 4px，几行之后整棵树就明显偏上（踩过）。
        #
        # 数字走 ``theme.tree_metric`` 而不是写死：皮肤包里的"自定义树型控件"
        # 可以覆盖它，没导入皮肤包时读到的就是原版实测值。
        return QSize(0, theme.tree_metric("peer_row"))

    def _group_size_hint(self) -> QSize:
        # 原版分组行 **18px**（§2.18 实测：分组标题 162 / 下一行 180，步进 18）
        return QSize(0, theme.tree_metric("group_row"))

    # ------------------------------------------------------------------
    # 遍历（树现在是三级，所有遍历都必须递归）
    # ------------------------------------------------------------------

    @staticmethod
    def _walk(item: QTreeWidgetItem):
        """深度优先遍历某个节点的所有后代。"""
        for j in range(item.childCount()):
            child = item.child(j)
            yield child
            yield from PeerTree._walk(child)

    def _top_items(self) -> list[QTreeWidgetItem]:
        out = []
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            if item is not None:
                out.append(item)
        return out

    def _iter_group_items(self) -> list[QTreeWidgetItem]:
        """所有分组行（含三级里的中间层），供画图标用。"""
        out: list[QTreeWidgetItem] = []
        for top in self._top_items():
            out.append(top)
            for node in self._walk(top):
                if node.data(0, _IS_GROUP_ROLE):
                    out.append(node)
        return out

    def _iter_peer_items(self) -> list[QTreeWidgetItem]:
        """所有好友行（不含分组行）。"""
        out: list[QTreeWidgetItem] = []
        for top in self._top_items():
            for node in [top, *self._walk(top)]:
                if not node.data(0, _IS_GROUP_ROLE):
                    out.append(node)
        return out

    def _expanded_groups(self) -> set[str]:
        return {
            item.data(0, _PEER_ROLE)
            for item in self._iter_group_items()
            if item.isExpanded()
        }

    def _restore_selection(self, ip: Optional[str]) -> None:
        if not ip:
            return
        item = self._find_item(ip)
        if item is not None:
            self.tree.setCurrentItem(item)

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def _find_item(self, ip: str) -> Optional[QTreeWidgetItem]:
        for item in self._iter_peer_items():
            if item.data(0, _IP_ROLE) == ip:
                return item
        return None

    def selected_ip(self) -> Optional[str]:
        item = self.tree.currentItem()
        if item is None:
            return None
        ip = item.data(0, _IP_ROLE)
        return ip or None

    def selected_peer_name(self) -> str:
        item = self.tree.currentItem()
        return item.data(0, _PEER_ROLE) if item is not None else ""

    def group_names(self) -> list[str]:
        """当前树里出现过的**自定义分组**名（不含三个固定顶层节点）。"""
        fixed = {_FRIENDS_ROOT, _SELF_LABEL, _BLOCKED_LABEL}
        out: list[str] = []
        for item in self._iter_group_items():
            name = str(item.data(0, _PEER_ROLE) or "")
            if name and name not in fixed and name not in out:
                out.append(name)
        return out

    # ------------------------------------------------------------------
    # 交互
    # ------------------------------------------------------------------

    def _on_search(self, text: str) -> None:
        self._keyword = (text or "").strip()
        self._apply_search()

    def _peer_matches(self, child: QTreeWidgetItem, kw: str) -> bool:
        if not kw:
            return True
        row = self.tree.itemWidget(child, 0)
        haystack = " ".join(
            [
                str(child.data(0, _PEER_ROLE) or ""),
                str(child.data(0, _IP_ROLE) or ""),
                row.peer.signature if isinstance(row, PeerRowWidget) else "",
                row.peer.host if isinstance(row, PeerRowWidget) else "",
                row.peer.login_name if isinstance(row, PeerRowWidget) else "",
                row.peer.note if isinstance(row, PeerRowWidget) else "",
            ]
        ).lower()
        return kw in haystack

    def _apply_search(self) -> None:
        """三级树的搜索：自下而上把"没有命中的分组"整枝隐藏。"""
        kw = self._keyword.lower()

        def unhide(node: QTreeWidgetItem) -> None:
            node.setHidden(False)
            for j in range(node.childCount()):
                unhide(node.child(j))

        if not kw:
            # ★ 空关键字时**一个都不许藏**。原版即使「黑名单 (0)」是空的也照样
            #   显示那一行（§2.19 逐像素复核时发现复写版把它整行藏掉了：
            #   下面的 `setHidden(visible == 0)` 逻辑在没有关键字时也生效，
            #   结果三个固定顶层节点里空的那个永远不出现 —— 好友树少一行）。
            for top in self._top_items():
                unhide(top)
            return

        def visit_group(node: QTreeWidgetItem) -> int:
            """返回该分组下可见的好友行数量（含所有后代）。"""
            visible = 0
            for j in range(node.childCount()):
                child = node.child(j)
                if child.data(0, _IS_GROUP_ROLE):
                    visible += visit_group(child)
                else:
                    match = self._peer_matches(child, kw)
                    child.setHidden(not match)
                    if match:
                        visible += 1
            # 分组本身也要能按名字被搜到（原版其实是只搜好友，这里更宽松友好）
            if kw and not visible and kw in str(node.data(0, _PEER_ROLE) or "").lower():
                visible = 1
                node.setHidden(False)
            else:
                node.setHidden(visible == 0)
            if kw and visible:
                node.setExpanded(True)
            return visible

        for top in self._top_items():
            visit_group(top)

    def _on_double_click(self, item: QTreeWidgetItem, _column: int) -> None:
        # 分组行没有展开箭头，双击它就当"折叠 / 展开"
        if item.data(0, _IS_GROUP_ROLE):
            item.setExpanded(not item.isExpanded())
            self._style_group_icon(item)
            return
        ip = item.data(0, _IP_ROLE)
        if not ip:
            return
        if item.data(0, _SELF_ROLE):
            # ★ 1.9.37（§2.187）用户：`主界面双击自己应该打开普通对话框允许
            #   自己和自己对话发图片或者文件，抖动等，而不是弹出修改名字框`。
            #   原版双击自己就是开一扇和自己的单聊窗；以前这里弹的是"改用户名"
            #   对话框（改名字的入口还在右键菜单「查看更改用户名及用户资料」里，
            #   没丢）。自聊窗里的发送走引擎的本地回显，不发报文。
            self.chatRequested.emit(ip)
            return
        self.chatRequested.emit(ip)

    def expand_all(self, expanded: bool = True) -> None:
        """「打开全部组员 / 收缩全部组成员」（原版图标栏菜单里的两项）。"""
        for item in self._iter_group_items():
            item.setExpanded(expanded)
            self._style_group_icon(item)

    def apply_palette(self, palette: Palette) -> None:
        """换肤：分组图标是自绘的、好友行颜色是内联的，都得重刷。"""
        self.palette = palette
        self._apply_tree_bg()
        self.empty_hint.setStyleSheet(f"color:{palette.text_muted};")
        for item in self._iter_group_items():
            self._style_group_icon(item)
        for row in self._rows.values():
            row.palette = palette
            row.refresh(row.online, row.peer)

    def _apply_tree_bg(self) -> None:
        """给好友树铺原版那条**横向渐变**底色（§2.18 逐像素采样空白行）。

        采样值：客户区 x3 `#ffffff` → x110 `#edf8fd` → x205 `#daf3fa`，
        **纵向不变**（所以 x2:1，水平方向）。

        ⚠️ **必须写成 widget 级 QSS**。`QTreeView` 真正绘制的是它的
        **viewport**，全局 QSS 里那条 `QTreeWidget {{ background-color }}`
        只画到外层 widget 上，viewport 照样露出窗口底色。
        这里把渐变写进控件自己的样式表，Qt 会把它应用到 viewport 上；
        再给 viewport 的 `QPalette.Base` 补一份**同样的梯度画刷**当双保险
        （delegate 画空行时走的是 palette）。
        """
        self.tree.setStyleSheet(
            "QTreeWidget { background: " + tree_gradient(self.palette) + ";"
            " border-top: 1px solid " + tree_edge(self.palette) + ";"
            " border-left: 1px solid " + tree_edge(self.palette) + ";"
            " border-right: 1px solid " + tree_edge(self.palette) + "; }"
        )
        grad = QLinearGradient(0.0, 0.0, 205.0, 0.0)
        for pos, color in tree_bg_stops(self.palette):
            grad.setColorAt(pos, QColor(color))
        viewport_palette = self.tree.viewport().palette()
        viewport_palette.setBrush(QPalette.Base, QBrush(grad))
        self.tree.viewport().setPalette(viewport_palette)

    def _emit_selection(self) -> None:
        ip = self.selected_ip()
        if ip:
            self._set_unread(ip, 0)

    def _show_context_menu(self, pos: QPoint) -> None:
        item = self.tree.itemAt(pos)
        menu = self.build_context_menu(item)
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def build_context_menu(self, item: Optional[QTreeWidgetItem]) -> QMenu:
        """构建右键菜单（**不弹出**）。

        弹出与构建分开，是为了让离屏测试能拿到菜单检查条目 —— 直接调
        ``menu.exec()`` 会把事件循环卡住，测试整轮挂死（这个坑踩过第二次）。

        §2.32（用户 1:1 截图实证）：原版是**两份菜单**，不是 §2.17 以为的
        "好友/分组共用一份"：

        * **空白处**右键 = 独立菜单：风格设置/皮肤颜色/界面设置/图标显示
          等外观入口 + 收拢/打开组成员 + 刷新（见 :meth:`_build_blank_menu`）；
        * **联系人/分组行**右键 = 大菜单：发送 → 资料/诊断/分组归属 →
          组管理 → 杂项 → 外观/最近联系人/其它功能/刷新（见
          :meth:`_build_peer_menu`）。Delphi 的 TPopupMenu 按上下文置灰，
          所以联系人行上「组织权限设置」「修改组名」是灰的（截图实证）。
        """
        if item is None:
            return self._build_blank_menu()
        return self._build_peer_menu(item)

    def set_current_skin(self, key: str) -> None:
        """同步当前皮肤 key（主窗口 apply_theme 时调用，勾选态用）。"""
        self._current_skin = key or "linx"

    # ------------------------------------------------------------------

    def _build_blank_menu(self) -> QMenu:
        """**空白处**右键菜单 —— 照原版截图逐行（§2.32），16 项无分隔线。"""
        menu = QMenu(self)

        def A(target, text: str, slot, **kw) -> QAction:
            act = _action(text, slot, parent=target, **kw)
            target.addAction(act)
            return act

        def U(target, text: str, why: str) -> QAction:
            act = _unsupported(text, why, parent=target)
            target.addAction(act)
            return act

        A(menu, tr("新建组…"), lambda: self.newGroupRequested.emit(""))
        U(menu, tr("管理组…"), tr("复写版只有一层本地视图分组，重命名请用「修改组名…」"))

        # 风格设置 ▸ —— 内置皮肤列表（勾选当前；选择即换肤）
        from .theme import skin_labels

        style_menu = menu.addMenu(tr("风格设置"))
        for key, label in skin_labels():
            act = QAction(label, style_menu)
            act.setCheckable(True)
            act.setChecked(key == self._current_skin)
            act.triggered.connect(lambda _=False, k=key: self.skinChangeRequested.emit(k))
            style_menu.addAction(act)

        # 皮肤颜色设置 ▸ —— 皮肤包导入/导出（官网："把皮肤颜色…做成皮肤包"）
        skin_menu = menu.addMenu(tr("皮肤颜色设置"))
        A(skin_menu, tr("导入皮肤包…"), lambda: self.skinPackageImportRequested.emit())
        A(skin_menu, tr("导出皮肤包…"), lambda: self.skinPackageExportRequested.emit())

        # 界面设置 ▸ —— 复写版可切的就是清爽资料
        ui_menu = menu.addMenu(tr("界面设置"))
        compact = QAction(tr("显示清爽资料"), ui_menu)
        compact.setCheckable(True)
        # ★ 构建期的 setChecked 是**程序性赋值**，必须 blockSignals ——
        # 否则勾选态为 True 时每次弹菜单都会 toggled(True) 误触发一次
        # "显示清爽资料：开"（写配置 + 日志噪音）。
        compact.blockSignals(True)
        compact.setChecked(self._compact_profile)
        compact.blockSignals(False)
        compact.toggled.connect(lambda v: self.compactProfileToggled.emit(bool(v)))
        ui_menu.addAction(compact)
        self._compact_actions.append(compact)

        U(menu, tr("图标显示设置…"), tr("复写版图标 = 原版位图 + 皮肤配色自绘，没有可调项"))
        U(menu, tr("显示清爽资料…"), tr("见上面「界面设置 ▸」"))

        A(menu, tr("收拢全部组成员"), lambda: self.tree.collapseAll())
        A(menu, tr("打开全部组成员"), lambda: self.tree.expandAll())
        U(menu, tr("查看所有备注用户信息资料"), tr("备注请右键单个好友 →「其它功能 ▸ → 修改备注…」"))
        U(menu, tr("发送消息/文件(自动检测对方在线时发送)"),
          tr("与原版实测一致：对方离线直接判失败，不排队补发（用户明确要求不做）"))
        U(menu, tr("对方在线发送信息查看管理"), tr("同上 —— 没有离线队列，也就没有队列管理"))
        A(menu, tr("增加其他网络好友…"), lambda: self.addSubnetRequested.emit())
        show_ver = QAction(tr("好友列表中暂时显示对方版本号"), menu)
        show_ver.setCheckable(True)
        show_ver.setChecked(bool(self._show_version))
        show_ver.toggled.connect(lambda v: self.showVersionToggled.emit(bool(v)))
        menu.addAction(show_ver)
        A(menu, tr("刷新"), lambda: self.refreshRequested.emit())
        return menu

    def _build_peer_menu(self, item: QTreeWidgetItem) -> QMenu:
        """**联系人/分组行**右键菜单 —— 照原版截图逐行（§2.32）。"""
        menu = QMenu(self)

        ip = ""
        group_name = ""
        if item is not None:
            if item.data(0, _IS_GROUP_ROLE):
                group_name = str(item.data(0, _PEER_ROLE) or "")
            else:
                ip = str(item.data(0, _IP_ROLE) or "")
                self.tree.setCurrentItem(item)

        has_peer = bool(ip)
        is_self_row = bool(item is not None and item.data(0, _SELF_ROLE))
        # 固定顶层节点不能被当成普通分组改名 / 移动
        is_fixed = group_name in {_FRIENDS_ROOT, _SELF_LABEL, _BLOCKED_LABEL}
        # 自己和被拉黑的人不该出现在"发送"目标里（原版对自己那行也只有部分项可用）
        can_send = has_peer and not is_self_row

        def A(target: QMenu, text: str, slot, **kw) -> QAction:
            """往 ``target`` 里加一条普通动作。

            ★ 这里**必须**把菜单本身作为 QAction 的 parent。

            PySide6 的 ``QMenu.addAction(QAction)`` 对**没有 parent** 的 QAction
            不接管所有权 —— 那个临时对象一被 Python 回收，底层动作就被销毁、
            从菜单里**静默消失**。实测::

                m = QMenu(); m.addAction(QAction("x")); gc.collect()
                m.actions()      # -> []  ← 没了

            复写版之前的右键菜单正是踩了这个坑：所有用 ``_action()``（无 parent）
            加的条目全部消失，只剩一个「排序方式」子菜单。
            所以这里统一走 ``A()``，句柄也由 ``menu`` 持有。
            """
            act = _action(text, slot, parent=target, **kw)
            target.addAction(act)
            return act

        def U(target: QMenu, text: str, why: str) -> QAction:
            act = _unsupported(text, why, parent=target)
            target.addAction(act)
            return act

        # ---- 1. 发送（截图前 3 行，无省略号）----
        A(menu, tr("发送消息"), lambda: self.chatRequested.emit(ip),
          enabled=can_send, tip="" if can_send else tr("选中一个好友后才能发送"))
        A(menu, tr("发送文件"), lambda: self.sendFileRequested.emit(ip), enabled=can_send)
        A(menu, tr("发送文件夹"), lambda: self.sendFolderRequested.emit(ip), enabled=can_send)
        A(menu, tr("查看他的共享文件…"), lambda: self.shareRequested.emit(ip),
          enabled=can_send,
          tip=tr("看他共享出来的文件（需要对方也是邻讯，§2.83）"))

        # ---- 2. 资料 / 诊断 / 分组归属 ----
        A(menu, tr("查看更改用户名及用户资料"), lambda: self.profileRequested.emit(ip),
          enabled=can_send, tip=tr("在聊天窗右侧「对方资料」里查看"))
        U(menu, tr("查看空间日志"), tr("空间日志是官方服务器功能，复写版纯局域网，没有对应实现"))
        # 截图里「诊断对方在线状态」没有 ▸ —— 是普通动作，不是子菜单（§2.32）
        A(menu, tr("诊断对方在线状态"), lambda: self.diagnoseRequested.emit(ip),
          enabled=can_send, tip=tr("向对方重发一次上线探测并刷新列表"))

        move = menu.addMenu("把好友移动到组…")
        move.setEnabled(can_send)
        if can_send:
            A(move, tr("我的好友（不分组）"), lambda: self.moveToGroupRequested.emit(ip, ""))
            for name in self.group_names():
                A(move, name, lambda _n=name: self.moveToGroupRequested.emit(ip, _n))
            if move.isEmpty():
                U(move, tr("（还没有其他分组）"), tr("先用下面的「新建组…」建一个"))
        else:
            U(move, tr("（先选中一个好友）"), tr("分组操作针对好友行"))

        auto_group = QAction(tr("我的好友分组下成员自动分组"), menu)
        auto_group.setCheckable(True)
        auto_group.setChecked(bool(self._auto_group))
        auto_group.toggled.connect(lambda v: self.autoGroupToggled.emit(bool(v)))
        menu.addAction(auto_group)
        U(menu, tr("隐身对该组成员可见"), tr("原版的组权限是它自己的扩展字段，实测对端不回执，复写版不做"))

        # ---- 3. 离线补发 / 快捷方式（原版这两项复写版都刻意不做）----
        later = menu.addMenu("对方在线时自动发送信息")
        U(later, tr("不排队（当前行为）"),
          tr("与原版实测行为一致：对方离线时直接判发送失败，不攒消息（用户明确要求）"))
        U(menu, tr("生成桌面快捷方式"),
          tr("跨平台实现成本高（Windows 要 COM，Linux 要 .desktop），暂不做"))

        # ---- 4. 分组管理（截图顺序：新建组 / 管理组 / 组织权限设置 / 修改组名）----
        A(menu, tr("新建组"), lambda: self.newGroupRequested.emit(ip))
        U(menu, tr("管理组"), tr("复写版只有一层本地视图分组，重命名请用「修改组名」"))
        U(menu, tr("组织权限设置"), tr("见上面的「隐身对该组成员可见」"))
        A(menu, tr("修改组名"), lambda: self.renameGroupRequested.emit(group_name),
          enabled=bool(group_name) and not is_fixed,
          tip="" if (group_name and not is_fixed) else tr("选中一个分组行后才能改名"))
        sort_menu = menu.addMenu(tr("排序"))
        for key, label in SORT_OPTIONS:
            label = tr(label)
            act = QAction(label, sort_menu)
            act.setCheckable(True)
            act.setChecked(self.sort_by == key)
            act.triggered.connect(lambda _=False, k=key: self._change_sort(k))
            sort_menu.addAction(act)
        # ---- 5. 杂项（截图 17-19 行）----
        A(menu, tr("增加其他网络好友…"), lambda: self.addSubnetRequested.emit())
        show_ver = QAction(tr("好友列表中暂时显示对方版本号"), menu)
        show_ver.setCheckable(True)
        show_ver.setChecked(bool(self._show_version))
        show_ver.toggled.connect(lambda v: self.showVersionToggled.emit(bool(v)))
        menu.addAction(show_ver)
        A(menu, tr("个人及系统设置…"), lambda: self.settingsRequested.emit())
        A(menu, tr("外观设置…"), lambda: self.settingsRequested.emit(),
          tip=tr("在设置窗「外观」页换皮肤/字体"))

        # ---- 6. 外观 / 最近联系人 / 其它功能（截图 20-23 行）----
        appearance = menu.addMenu("显示清爽资料")
        compact = QAction(tr("显示清爽资料"), appearance)
        compact.setCheckable(True)
        compact.blockSignals(True)
        compact.setChecked(self._compact_profile)
        compact.blockSignals(False)
        compact.toggled.connect(lambda v: self.compactProfileToggled.emit(bool(v)))
        appearance.addAction(compact)
        self._compact_actions.append(compact)

        recent = menu.addMenu("最近联系人")
        recents = list(self.recent_provider())[:8]
        if recents:
            for peer_ip, label in recents:
                A(recent, label, lambda _ip=peer_ip: self.chatRequested.emit(_ip))
            recent.addSeparator()
            A(recent, tr("打开最近联系人列表"),
              lambda: self.recentContactsRequested.emit())
        else:
            U(recent, tr("（还没有聊天记录）"), tr("发一条消息后这里就会列出对方"))

        extra = menu.addMenu("其它功能")
        if has_peer:
            A(extra, tr("窗口抖动"), lambda: self.knockRequested.emit(ip))
            A(extra, tr("查看聊天记录"), lambda: self.historyRequested.emit(ip))
            A(extra, tr("修改备注…"), lambda: self.noteEditRequested.emit(ip))
            A(extra, tr("从列表移除"), lambda: self.removeRequested.emit(ip))
        A(extra, tr("移出所有离线用户"), lambda: self.removeAllOfflineRequested.emit())

        A(menu, tr("刷新"), lambda: self.refreshRequested.emit())

        return menu

    def set_view_flags(self, *, auto_group: bool, show_version: bool,
                       compact_profile: bool | None = None) -> None:
        """让右键菜单里的勾选项反映当前配置（主窗口在刷新时调用）。"""
        self._auto_group = bool(auto_group)
        self._show_version = bool(show_version)
        if compact_profile is not None:
            self._compact_profile = bool(compact_profile)
        for act in self._compact_actions:
            act.blockSignals(True)
            act.setChecked(self._compact_profile)
            act.blockSignals(False)

    def _change_sort(self, key: str) -> None:
        self.sort_by = key
        self.sortChanged.emit(key)

    # ------------------------------------------------------------------
    # 未读 / 输入状态
    # ------------------------------------------------------------------

    def _set_unread(self, ip: str, count: int) -> None:
        self._unread[ip] = count
        row = self._rows.get(ip)
        if row is not None:
            row.set_unread(count)

    def set_unread(self, ip: str, count: int) -> None:
        self._set_unread(ip, count)

    def bump_unread(self, ip: str) -> int:
        self._unread[ip] = self._unread.get(ip, 0) + 1
        row = self._rows.get(ip)
        if row is not None:
            row.set_unread(self._unread[ip])
        return self._unread[ip]

    def set_typing(self, ip: str, typing: bool) -> None:
        if typing:
            self._typing.add(ip)
        else:
            self._typing.discard(ip)
        row = self._rows.get(ip)
        if row is not None:
            row.set_typing(typing)

    def update_peer(self, peer: Peer, online: bool) -> None:
        row = self._rows.get(peer.ip)
        if row is not None:
            row.refresh(online, peer)

    # ------------------------------------------------------------------
    # 拖放发送
    # ------------------------------------------------------------------

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        paths = paths_from_mime(event.mimeData())
        if not paths:
            return
        # 优先发给鼠标落点上的好友，没有则发给当前选中项
        item = self.tree.itemAt(event.position().toPoint())
        ip = item.data(0, _IP_ROLE) if item is not None else None
        ip = ip or self.selected_ip()
        if not ip:
            return
        event.acceptProposedAction()
        self.dropFilesOnPeer.emit(ip, paths)


def _action(text: str, slot, *, enabled: bool = True, tip: str = "",
            parent: Optional[QMenu] = None) -> QAction:
    """造一个普通的菜单动作。

    ★ ``parent`` **一定要给**（传菜单本身）。PySide6 里
    ``QMenu.addAction(QAction)`` 对没有 parent 的 QAction 不接管所有权 ——
    Python 那边的临时对象一被回收，动作就被销毁、从菜单里静默消失。
    （实测：``m.addAction(QAction("x")); gc.collect(); m.actions() == []``）
    """
    act = QAction(text, parent)
    act.triggered.connect(lambda _=False: slot())
    act.setEnabled(enabled)
    if tip:
        act.setToolTip(tip)
        act.setStatusTip(tip)
    return act


def _unsupported(text: str, why: str, *, parent: Optional[QMenu] = None) -> QAction:
    """复写版还没有的能力：**保留原版的条目与位置**，但置灰并说明原因。

    比"干脆不显示"更忠实（原版菜单的长度、分组节奏一眼就能对上），
    也比"显示了却点不动又不说为什么"更友好。
    """
    return _action(text, lambda: None, enabled=False, tip=why, parent=parent)
