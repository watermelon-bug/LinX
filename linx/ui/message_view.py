"""消息区：原版飞秋的「连续文本流」。

原版聊天窗的消息区是一个 RichEdit：**没有气泡、没有头像**，就是一条接一条
往下排的文本 ——

    hana 23:48:01
    在的

    ⓘ PC 给您发送了 1 个文件(夹),请在右侧接收.时间 23:33:59.

复写版早期用的是微信式左右分栏气泡，视觉上更像现代 IM，但和原版差得远。
这里改回文本流：用只读 :class:`QTextEdit` 承载。选它不只是因为"像"——

  * 连续文本只对应一个 QTextDocument，几千条消息也不卡；部件版每条约 3 个
    QWidget，滚动时要反复布局；
  * 整段可以像原版那样直接拖动选择、复制；
  * 富文本标记 ``{/font;...;}`` 渲染出的 HTML 片段能原样 ``insertHtml`` 进来。

**状态更新怎么定位**：回执到达、发送失败时要把提示补到**那条消息**下面。
做法是给每条消息占用的文本块挂一个 :class:`_BlockTag`（记 ``uid`` 与 ``kind``），
更新时遍历文档找同 ``uid`` 的块。因为失败提示是"另起一行"而不是改写原正文，
更新就退化成"在末尾补一块"，不必做块范围的删除重建 —— 少掉一整类边界 bug
（删首块 / 删末块 / 全文档只剩一块时的段落符合并）。
"""

from __future__ import annotations

import base64
import html
import logging
import os
import tempfile
import time
from typing import Optional

from PySide6.QtCore import (
    QMimeData, QPoint, QRect, Qt, QTimer, QUrl, QUrlQuery, Signal,
)
from PySide6.QtGui import (
    QDrag,
    QDesktopServices,
    QImage,
    QPixmap,
    QTextBlockFormat,
    QTextBlockUserData,
    QTextCursor,
    QTextDocument,
    QTextImageFormat,
    QTextOption,
)
from PySide6.QtWidgets import QApplication, QFrame, QMessageBox, QTextBrowser, QWidget

from ..core.fileops import delete_forever, move_to_trash
from ..model import groups as _groups
from ..model.message import (
    Direction,
    Message,
    MessageKind,
    MessageState,
    inline_image_path,
)
from ..model.notice import receive_all_text, receive_done_text  # noqa: F401 - 对外再导出
from ..protocol import lzw_image as _lzw
from ..protocol.inline_image import split_marker
from . import rich_text as rich
from .theme import Palette, _shade, content_font
from .widgets import reveal_in_file_manager
from ..i18n import tr, TrTable

log = logging.getLogger("linx.ui.message_view")

#: 一条消息与上一条之间的留白（块顶边距，像素）
_BLOCK_GAP = 6

#: 「多人发送」标记（§2.144）。**半角括号**，逐字节照抄 ``feiq.exe`` 里的
#: GBK 串 ``(多人发送)``（VA 0xE78698）—— 原版渲染侧判 ``option & 0x800``
#: 就把这段直接 ``+=`` 到消息头后面，前面带一个空格。
MULTICAST_TAG = "(多人发送)"

# --------------------------------------------------------------------------
# 消息方向配色（照原版截图采样，§2.13）：
# 收到的消息「发送者 时间」是**蓝色**，发出的（自己）是**绿色**；
# 正文黑色、相对发送者行**缩进一个字符**；系统提示行蓝色。
# 原版发送者行不是粗体（宋体 12px 下粗细看不出差别），这里也不加粗。
# --------------------------------------------------------------------------
_COLOR_IN = "#1414c8"
_COLOR_OUT = "#008040"
#: 系统提示（上下线 / 抖动 / 收发文件）的蓝色 —— 原版截图采样 (33,89,222)。
#: 原来沿用收到消息的 #1414c8，比原版**深一截**，一排系统行看着发黑。
_COLOR_SYSTEM = "#2159DE"
#: 提示行行首那个 ``ⓘ`` 的颜色。原版是浅蓝紫底、白 i 的 16×16 小位图，比正文
#: 淡一档；字符版画不出"圆底"，只能靠颜色拉近距离（实测 1:1 看已经很像）。
_COLOR_NOTICE_ICON = "#7FA3D8"


def _accent_pair(palette) -> tuple[str, str, str]:
    """(收到, 发出, 系统) 三色。§2.34 对比度：浅色皮肤沿用原版蓝/绿；
    深色皮肤换成亮系（原先的 #1414c8 / #008040 在深底上几乎看不见）。

    Apple 格局单独一套：收到 = 正文标签色，发出 = 强调蓝，系统/提示 = 次要灰
    （消息区是白底/深底卡片，蓝和灰都按令牌走，不再用原版 navy/墨绿）。"""
    if palette is not None and getattr(palette, "is_apple", False):
        return palette.text, palette.primary, palette.text_muted
    if palette is not None and getattr(palette, "dark", False):
        return (
            _shade(palette.primary, 0.30),
            _shade("#7ee2a8", 0.0),
            _shade(palette.primary, 0.38),
        )
    return _COLOR_IN, _COLOR_OUT, _COLOR_SYSTEM


def _link_color(palette) -> str:
    """消息里「打开文件 / 对话」这类链接的颜色。"""
    if getattr(palette, "is_apple", False):
        return palette.primary
    return palette.primary_dark if getattr(palette, "dark", False) else _COLOR_LINK
#: 正文相对发送者行的缩进（像素，约一个中文字宽）
_BODY_INDENT = 16

#: 内嵌图片资源的 URL 前缀（``linximg:<uid>``）
IMAGE_SCHEME = "linximg:"

#: 内嵌图片显示的**兜底最小宽度**（像素）。
#:
#: ★ 1.9.28（§2.168）：以前是**固定上限 280**，于是原版发来的 1920 宽截图在聊天窗里
#: 被压成 280 宽的小方块，用户看到的就是"图收到了，但大小被缩了"。原版是把图铺到
#: 聊天区宽度，所以现在按**视口宽度**算，这个常量只当"窗口很窄时的最小值"。
_MAX_IMAGE_WIDTH = 280

#: 拖出保存时**可以原样拖**的后缀（拖出去的文件资源管理器/看图器要能打开）。
#: ``.img`` 不在里面：那是飞秋的 LZW 压缩图，得先转 PNG 再拖（§2.44）。
_DRAG_KEEP_EXTS = frozenset({".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp"})


class _BlockTag(QTextBlockUserData):
    """挂在文本块上的标记：这块属于哪条消息、扮演哪些角色。

    ``kinds`` 是**集合**：``update_message`` 补状态时用 ``join_first`` 复用
    上一块（比如把图片插进消息头那一块），同一块会先后承担 ``head`` 和
    ``image`` 两个角色。以前只存单个 ``kind``，后写的把 ``head`` 覆盖掉，
    于是再补一次状态时"head 缺失"，消息头会被重复插一遍（§2.41）。
    """

    __slots__ = ("uid", "kinds")

    def __init__(self, uid: str, kind: str) -> None:
        super().__init__()
        self.uid = uid
        self.kinds = {kind}

    @property
    def kind(self) -> str:
        """本块最近一次写入的角色（只为日志/调试方便）。"""
        return next(iter(self.kinds), "")


def _load_image_any(path: str) -> QImage:
    """尽可能把文件读成位图（后缀认不出、飞秋 LZW! 格式都能救回来）。

    ``QImage(path)`` 是**按后缀挑解码器**的：历史版本收到的飞秋压缩图存成了
    ``.img``，后缀一认不出就直接 ``isNull()``。这里按内容重来一遍：
    先看是不是飞秋 ``LZW!``（解压包成 BMP），否则交给 ``fromData`` 嗅探。
    """
    try:
        with open(path, "rb") as fp:
            data = fp.read()
    except OSError:
        return QImage()
    if not data:
        return QImage()
    bmp = _lzw.to_bmp(data)
    if bmp is not None:
        return QImage.fromData(bmp)
    return QImage.fromData(data)


def _span(text: str, *, color: str, size: Optional[int] = None, bold: bool = False) -> str:
    """把一个**已经转义过**的片段包成带样式的 span。"""
    css = [f"color:{color}"]
    if size:
        css.append(f"font-size:{size}pt")
    if bold:
        css.append("font-weight:600")
    return f'<span style="{";".join(css)}">{text}</span>'


def _block(*, top: int = 0, bottom: int = 0, indent: int = 0) -> QTextBlockFormat:
    fmt = QTextBlockFormat()
    fmt.setTopMargin(top)
    fmt.setBottomMargin(bottom)
    fmt.setAlignment(Qt.AlignLeft)
    if indent:
        fmt.setLeftMargin(indent)
    return fmt


def day_text(stamp: float) -> str:
    """时间戳 → 日期串（``2026-10-25``），跨日分隔与记录页头共用（§2.78）。"""
    return time.strftime("%Y-%m-%d", time.localtime(stamp or time.time()))


def message_head(msg: Message, peer_name: str, self_name: str = "我") -> str:
    """消息头（原版是「发送者 时间」一行）。

    原版对收发双方用**同样的**格式，方向上不做左右区分 —— 靠名字本身就能
    分辨（自己的昵称和对方的不一样）。

    ★ 群会话（``grp:<群号>``）的名字**不是** ``peer_name``：那里存的是群名，
    而群里一条消息是谁说的信息在正文前缀里（:func:`groups.group_message_text`）。
    拿群名当消息头会得到「研发组 21:12:07」，同一秒里三个人说话全一个样。
    """
    if msg.direction == Direction.OUT:
        name = self_name or "我"
    elif _groups.is_group_session(msg.peer_ip):
        sender, _body = _groups.split_sender(msg.text)
        name = sender or peer_name or msg.peer_name or msg.peer_ip
    else:
        name = peer_name or msg.peer_name or msg.peer_ip
    stamp = time.strftime("%H:%M:%S", time.localtime(msg.timestamp or time.time()))
    head = f"{name} {stamp}"
    # ★ 1.9.5（§2.144）：原版「与多人对话」群发出去的消息，消息头后面带
    #   `` (多人发送)``。判定依据是报文 option 的 ``MULTICASTOPT (0x800)``，
    #   反汇编证据见 ``Message.multicast`` 的注释。
    #   ⚠️ 括号是**半角** ``( )`` —— 与 ``feiq.exe`` 里那段 GBK 串
    #   ``(多人发送)``（VA 0xE78698）逐字节一致，别顺手改成全角。
    if getattr(msg, "multicast", False):
        head += f" {MULTICAST_TAG}"
    return head


def head_color(msg: Message, palette=None) -> str:
    """消息头颜色：收到=蓝、发出=绿（原版规则；深色皮肤用亮系，§2.34）。"""
    color_in, color_out, _system = _accent_pair(palette)
    return color_out if msg.direction == Direction.OUT else color_in


def file_notice_text(msg: Message, peer_name: str, self_name: str = "我") -> str:
    """纯文件消息在聊天区要显示的**那行系统提示**（照原版逐字）。

    原版截图（1:1）里，收发文件在消息区**没有**"发送者 时间"头、也没有附件名，
    只有一行蓝色系统提示：

    * 发出：``您给 PC 发送了 1 个文件,0 个文件夹，共计 1 个.(时间:16:23:25)``
    * 收到：``PC 给您发送了 1 个文件(夹),请在右侧接收.时间 16:24:05.``

    标点也是照抄的（第一处**半角**逗号、第二处**全角**逗号、结尾半角句点）——
    这种地方宁可难看也别自作主张，用户是拿原版截图逐字对的。
    收到的这句**不带任何文件名**（文件名只在右上「要接收的文件」里出现）。
    """
    stamp = time.strftime("%H:%M:%S", time.localtime(msg.timestamp or time.time()))
    peer = peer_name or msg.peer_name or msg.peer_ip
    atts = list(msg.attachments)
    total = len(atts)
    if msg.direction == Direction.OUT:
        files = sum(1 for a in atts if not a.is_directory)
        dirs = total - files
        return (
            tr('您给 {0} 发送了 {1} 个文件,{2} 个文件夹，共计 {3} 个.(时间:{4})').format(peer, files, dirs, total, stamp)
        )
    return tr('{0} 给您发送了 {1} 个文件(夹),请在右侧接收.时间 {2}.').format(peer, total, stamp)


# --------------------------------------------------------------------------
# 接收完成提示（§2.70）
#
# 原版收完文件会在聊天区留三样本子（1:1 截图逐字）：
#
#     ⓘ 文件 讲话.pdf 接收完成， 保存路径： “c:\software\linx\Recv Files\讲话.pdf” 。
#        打开文件  打开所在文件夹  删除  永久删除
#     ⓘ 文件全部接收完成。 总共大小: 1.0MB 平均速度:65.3MB/s 费时:0.01秒 共1个文件:讲话.pdf
# --------------------------------------------------------------------------

#: 「打开文件 / 打开所在文件夹 / 删除 / 永久删除」这四个链接的自定义 scheme。
#: **不能用 file://** —— 同一行里既有"打开文件"又有"打开所在文件夹"，光看路径
#: 分不出该做哪个动作。
ACTION_SCHEME = "linxact"

#: 原版链接色（截图采样 `(0,0,128)`，即标准 navy），比系统提示的蓝更深。
_COLOR_LINK = "#000080"

#: 四个操作链接的缩进（与正文同宽，原版链接行也缩进一个字宽）
_ACTION_INDENT = 16

_FILE_ACTIONS: tuple[tuple[str, str], ...] = TrTable((
    ("open", tr("打开文件")),
    ("reveal", tr("打开所在文件夹")),
    ("delete", tr("删除")),
    ("purge", tr("永久删除")),
))


def action_href(action: str, path: str) -> str:
    """把一个操作编成链接 href。

    ★ 路径用 **base64url** 装载，不是 percent 编码。原因：``QUrlQuery`` 的
    ``queryItemValue`` 只做 PrettyDecoded，``%3A``（Windows 盘符的冒号）会被
    原样留下 —— 实测拿回来是 ``c%3A\\…``，路径就废了。base64 只有
    ``A-Za-z0-9-_`` 和结尾的 ``=``，放进 query 里怎么解析都不会走样。
    """
    token = base64.urlsafe_b64encode(path.encode("utf-8")).decode("ascii")
    return f"{ACTION_SCHEME}://{action}?p={token.rstrip('=')}"


def decode_action_url(url: QUrl) -> tuple[str, str]:
    """把 ``linxact://`` 链接还原成 ``(动作, 路径)``；不是这种链接返回空。"""
    if url.scheme() != ACTION_SCHEME:
        return "", ""
    token = QUrlQuery(url).queryItemValue("p")
    pad = "=" * (-len(token) % 4)
    try:
        path = base64.urlsafe_b64decode(token + pad).decode("utf-8")
    except (ValueError, UnicodeDecodeError):  # 链接被改坏
        return url.host(), ""
    return url.host(), path


def _no_break(text: str) -> str:
    """在字与字之间插 word joiner（U+2060），禁止在这里换行。

    不插的话，窄窗口下「永久删除」会被拆成「永」+「久删除」、「删除」拆成
    「删」+「除」—— 中文在 Qt 里可以在任意两个字之间断行。实测 U+2060
    能让 Qt 尊重"整词不拆"，代价是 ``toPlainText()`` 里会夹着零宽字符
    （看不见，但断言文本时要先剔掉）。
    """
    return "\u2060".join(text)


def actions_html(path: str, palette: Palette) -> str:
    """「打开文件  打开所在文件夹  删除  永久删除」那一行。"""
    color = _link_color(palette)
    links = [
        f'<a href="{action_href(action, path)}" '
        f'style="color:{color};text-decoration:underline">{_no_break(label)}</a>'
        for action, label in _FILE_ACTIONS
    ]
    return "&nbsp;&nbsp;".join(links)


def group_head_html(
    msg: Message, peer_name: str, palette: Palette, self_name: str = "我"
) -> str:
    """原版群消息头：``HOST(NICK)(MAC对话) HH:MM:SS``，「对话」是蓝色链接。

    ★ 1.8.7（§2.93）：只有**别人发的**群文本消息才有这颗链接 —— 自己发的
    不能点自己的「对话」（原版也没有）。身份串由
    :func:`linx.model.groups.group_wire_sender` 生成、落在 ``Message.note``
    （messages 表本来就有这一列），所以从历史库重放的老消息也照样有链接，
    **不用改 Message 模型、也不用改群消息正文前缀**。

    返回空串表示"这条不是带 IP 的群消息"，调用方退回普通纯文本消息头。
    """
    if (
        # ★ 1.9.17（§2.157）：群里的内嵌图片也是别人发的消息，一样要显示
        #   ``NICK(MAC对话)`` 头。以前只认 TEXT，图一挂上 kind 变
        #   IMAGE，那颗蓝色「对话」链接就凭空消失了。
        msg.kind not in (MessageKind.TEXT, MessageKind.IMAGE)
        or not _groups.is_group_session(msg.peer_ip)
    ):
        return ""
    prefix, ip = _groups.parse_wire_sender(msg.note)
    if not prefix:
        return ""
    stamp = time.strftime("%H:%M:%S", time.localtime(msg.timestamp or time.time()))
    color = head_color(msg, palette)
    if msg.direction == Direction.OUT or not ip:
        # ★ 1.9.73（§2.227）：**自己发的**群消息同样有 ``名字(MAC`` 头，
        #   只是没有「对话」链接（原版也不给自己做链接）。
        return (
            f'<span style="color:{color}">{html.escape(prefix)}) '
            f"{html.escape(stamp)}</span>"
        )
    link = _link_color(palette)
    href = action_href("chat", ip)
    return (
        tr('<span style="color:{0}">{1}<a href="{2}" style="color:{3};text-decoration:underline">对话</a>) {4}</span>').format(color, html.escape(prefix), href, link, html.escape(stamp))
    )


def message_blocks(
    msg: Message, peer_name: str, palette: Palette, self_name: str = "我"
) -> list[tuple[QTextBlockFormat, str, str]]:
    """把一条消息拆成 ``[(块格式, HTML 片段, 标记种类)]``。

    块是"段落"级的：消息头一块、正文一块、附件一块、失败提示一块。
    分开的好处是每块能有自己的间距与颜色，也方便状态更新时按 ``kind`` 定位。
    """
    out: list[tuple[QTextBlockFormat, str, str]] = []

    # ★ §2.69 **纯文件消息**（没有正文）走原版那套：一条蓝色系统提示，
    #   没有"发送者 时间"头、不列文件名。1.5.7 之前渲染成
    #       haha 16:23:49
    #         📄 a.txt (12 B)
    #   两行 —— 用户拿原版截图对比后明确要求改成原版的样子。
    #   带正文的附件消息仍然保留"消息 + 附件行"（那种是真正的聊天内容）。
    #   ★ 内嵌图（``MessageKind.IMAGE``）**不在**这条规则里：它是自动接收的，
    #   说"请在右侧接收"会误导人。
    if msg.kind == MessageKind.FILE and not (msg.text or "").strip() and msg.attachments:
        out.append(
            (
                _block(top=_BLOCK_GAP),
                _span("ⓘ", color=_COLOR_NOTICE_ICON)
                + " "
                + _span(
                    html.escape(file_notice_text(msg, peer_name, self_name)),
                    color=_accent_pair(palette)[2],
                ),
                "system",
            )
        )
        if msg.direction == Direction.OUT and msg.state == MessageState.FAILED:
            reason = msg.error or "对方没有回应"
            out.append(
                (
                    _block(indent=_BODY_INDENT),
                    _span(tr('⚠ 发送失败：{0}').format(html.escape(reason)), color=palette.accent),
                    "error",
                )
            )
        return out

    out.append(
        (
            _block(top=_BLOCK_GAP),
            group_head_html(msg, peer_name, palette, self_name)
            or _span(
                html.escape(message_head(msg, peer_name, self_name)),
                color=head_color(msg, palette),
            ),
            "head",
        )
    )

    if msg.kind == MessageKind.KNOCK:
        # 原版把抖动当**系统提示**渲染（蓝色）：
        #   收：「对方刚给您发送了一个闪屏振动.(时间 xx:xx:xx)」
        #   发：「您给对方发送了一个闪屏振动。」
        stamp = time.strftime("%H:%M:%S", time.localtime(msg.timestamp or time.time()))
        text = (
            tr("您给对方发送了一个闪屏振动。")
            if msg.direction == Direction.OUT
            else tr('对方刚给您发送了一个闪屏振动.(时间 {0})').format(stamp)
        )
        out.append(
            (
                _block(indent=_BODY_INDENT),
                _span(text, color=_accent_pair(palette)[2]),
                "body",
            )
        )
    elif msg.text:
        # ★ 内嵌图片那条消息的正文**就是占位标记** `/~#>tid<B~`（协议要求先发它，
        #   图才有位置，见 protocol/inline_image）。标记是给对端的内核看的，
        #   不该出现在界面上 —— 以前重开聊天窗时会看到赤裸裸的
        #   `/~#>4f5eef68<B~` 一行，就是这里漏了过滤。
        #   图本身由下面的 <img> 画出来；标记之外还有真正的说明文字时照样显示。
        body = msg.text
        override: Optional[str] = None
        if msg.kind == MessageKind.IMAGE:
            _tid, body = split_marker(body)
            if body != msg.text:
                override = body  # 有富文本也按纯文本走：占位标记不参与富文本
        # ★ 群消息的「名字: 」前缀已经搬到消息头上了（见 message_head），
        #   正文里再留一份就是「张三 21:12:07 / 张三: 收到」两行都报名字。
        #   群消息本来就不支持富文本（发的时候是原样文本），
        #   所以这里直接走 plain_text 分支，不碰 rich_runs。
        if (
            msg.direction == Direction.IN
            # ★ 1.9.17：群 IMAGE 消息的正文同样带 ``昵称: `` 前缀，
            #   不拆就会在图下面多出一行孤零零的 ``haha:``（§2.157）。
            and msg.kind in (MessageKind.TEXT, MessageKind.IMAGE)
            and _groups.is_group_session(msg.peer_ip)
        ):
            _sender, body = _groups.split_sender(body)
            override = body
        if body.strip():
            out.append(
                (
                    _block(indent=_BODY_INDENT),
                    rich.render_message(
                        msg, base_color=palette.text, plain_text=override
                    ),
                    "body",
                )
            )

    image = inline_image_path(msg)
    if image:
        # 内嵌图片：``<img>`` 的 src 是一个自定义 URL，真正的位图由
        # MessageView 在写块之前用 ``addResource`` 挂到文档上
        # （QTextDocument 不认 data: URI，只能走资源机制）。
        #
        # ⚠️ 图片下面**不跟**"温馨提醒：双击图片可查看和编辑图片内容！"
        # 那一行（用户明确要求去掉那行提示，§2.42）。但**双击本身**在 1.9.29
        # 又加回来了（§2.170）：双击图片打开看图窗口，见
        # ``MessageView.mouseDoubleClickEvent``。两件事分开，别一起删。
        out.append(
            (
                _block(indent=_BODY_INDENT),
                f'<img src="{IMAGE_SCHEME}{msg.uid}">',
                "image",
            )
        )
    elif msg.attachments:
        rows = []
        for att in msg.attachments:
            icon = "📁" if att.is_directory else "📄"
            size = _span(f"（{att.human_size()}）", color=palette.text_muted)
            if att.local_path and os.path.exists(att.local_path):
                # 已经落地的文件做成链接：点一下就在文件管理器里定位。
                # （原版气泡里的"打开"按钮，改文本流后由链接承担同一职责。）
                href = QUrl.fromLocalFile(att.local_path).toString()
                label = (
                    f'<a href="{href}" style="color:{palette.primary_dark};'
                    f'text-decoration:none">{icon} {html.escape(att.name)}</a>'
                )
            else:
                label = f"{icon} {html.escape(att.name)}"
            rows.append(f"{label}{size}")
        out.append((_block(indent=_BODY_INDENT), "<br/>".join(rows), "attach"))

    if msg.direction == Direction.OUT and msg.state == MessageState.FAILED:
        reason = msg.error or "对方没有回应"
        out.append(
            (
                _block(indent=_BODY_INDENT),
                _span(tr('⚠ 发送失败：{0}').format(html.escape(reason)), color=palette.accent),
                "error",
            )
        )

    return out


class MessageView(QTextBrowser):
    """连续文本流的消息区。

    基类选 :class:`QTextBrowser` 而不是 :class:`QTextEdit`：前者天生只读，
    且带 ``anchorClicked`` 信号 —— 附件落地后要能点开（原版气泡上那个
    "打开"按钮的替代）。只读是硬要求，用户不该能改历史记录。

    **双击图片 = 查看和编辑图片内容**（§2.170）：原版就有这条路径，§2.42 曾
    按用户要求删掉（它会干扰选词），1.9.29 又按用户要求加回来 —— 单聊窗、
    群聊窗共用本视图，所以两边同时生效。双击**必须真的点在图上**
    （:meth:`image_uid_at`），点在文字上照旧是选词；图片下面**不显示**
    "双击可查看"那行提示（用户不要那行）。

    **图片可以拖出去保存**（§2.44）：在图片上按住左键拖到资源管理器/桌面，
    松手就是一份文件（拖动带的是本地文件 URL，不是位图，落地方就改名/移动/复制
    都由系统负责）。拖的起点必须是图片本身，否则照旧走选词。
    """

    #: 一条**本地提示**产生了，但落库得由上层来做（消息区不知道对端 IP、
    #: 也不该直接碰历史库）。只用于"文件已删除 / 已移到回收站"这种从链接里
    #: 触发的提示（§2.79）；其余提示由 ``ChatWindow`` 在产生处就落库。
    notePersistRequested = Signal(str)

    #: ★ 1.8.7：群消息头上的「对话」链接被点了 —— 带上发送方 IP，
    #:   由 GroupChatWindow 转给 MainWindow 打开单聊窗（§2.93）。
    chatRequested = Signal(str)

    def __init__(
        self,
        palette: Palette,
        parent: Optional[QWidget] = None,
        *,
        self_name: str = "我",
        show_date_divider: bool = True,
    ):
        super().__init__(parent)
        self.palette = palette
        self.self_name = self_name or "我"
        # 原版群聊窗**没有**「— 2026-11-06 —」那行日期分隔（用户拿截图逐项
        # 对过）；单聊窗保留（§2.78 跨日要显示日期）。所以按窗口给开关。
        self.show_date_divider = bool(show_date_divider)
        self.setObjectName("chatView")
        # ★ §2.61：消息区是**宋体 12pt**（原版正文墨迹 15px，我们原来只有 9pt）。
        #   QSS 里 `QTextEdit#chatView` 也写了同一号，但控件字体与**文档默认字体**
        #   是两回事：只改 QSS，`insertHtml` 进来的内容仍可能走文档默认的 10pt，
        #   所以这里两处都设。字体对象必须用 content_font()（含 NoAntialias/
        #   平台字体族），直接 setPointSize 会丢掉 styleStrategy。
        _content = content_font()
        self.setFont(_content)
        self.document().setDefaultFont(_content)
        self.setReadOnly(True)
        self.setFrameShape(QFrame.NoFrame)
        self.setUndoRedoEnabled(False)
        self.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setTextInteractionFlags(
            Qt.TextSelectableByMouse
            | Qt.TextSelectableByKeyboard
            | Qt.LinksAccessibleByMouse
        )
        # ★★ 必须关掉 openLinks：它是 QTextBrowser 默认 True 的"**就地跳转**"开关。
        #   `setOpenExternalLinks(False)` 只管"外部链接要不要交给系统浏览器"，
        #   **不管**点 `file://` 时浏览器自己 `setSource()` 换文档 —— 实测点一下
        #   附件名，整个消息区就被那个文件的内容替换掉了（点 .xlsx 变成一屏乱码、
        #   点不认识的类型变成空白），用户看到的就是"聊了几句，点开文件后聊天
        #   记录全没了"。关掉之后只发 `anchorClicked`，跳转由 `_on_anchor` 接管。
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.anchorClicked.connect(self._on_anchor)
        self.document().setDocumentMargin(8)
        self._uids: set[str] = set()
        #: 上一次写进文档的日期（"2026-10-25"）—— 换天时先插一行日期分隔（§2.78）
        self._last_day = ""
        #: 文档里是否已经有内容（决定日期分隔要不要复用首块，免得顶部多一个空行）
        self._doc_has_content = False
        #: ``uid -> 图片本地路径``（收到但还没下载完的图这里没有条目）
        self._image_paths: dict[str, str] = {}
        #: 按下时命中的图片 uid（"拖出保存"用它判断这次拖动是不是从图片起手）
        self._press_image_uid = ""
        self._press_pos = QPoint()
        #: ``uid -> 拖出用的临时 PNG``（源文件是 .img/GIF 之类要重编码时用）
        self._drag_cache: dict[str, str] = {}
        self._drag_dir = ""

        #: ★ 1.9.50（§2.203）：上一次把图缩到多宽。
        self._fit_width = 0
        #: 重挂图片的合并定时器（连续 resize 只重挂一次，120ms 内的抖动全吃掉）。
        self._refit_timer = QTimer(self)
        self._refit_timer.setSingleShot(True)
        self._refit_timer.setInterval(120)
        self._refit_timer.timeout.connect(self._refit_images)

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def has_uid(self, uid: str) -> bool:
        return uid in self._uids

    def uid_count(self) -> int:
        return len(self._uids)

    def plain_text(self) -> str:
        """整段纯文本（测试与"复制全部"用）。"""
        return self.toPlainText()

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------

    def append_message(self, msg: Message, peer_name: str) -> None:
        """在末尾追加一条消息。

        同一个 ``uid`` 重复投递会被忽略 —— 送达回执到达时上层会重放同一条
        消息，不挡的话界面会出现两遍。

        **跨日时先插一行日期**（§2.78）：原版消息头只有 ``HH:MM:SS``，
        翻到自己昨天的聊天记录时分不清是哪天，用户明确要求补上日期。
        """
        if msg.uid in self._uids:
            return
        if msg.kind == MessageKind.SYSTEM:
            # 本地提示（已开始接收 / 接收完成 / 已删除…）没有"发送者 时间"头，
            # 渲染成一行系统提示，跟当初实时写进去的一模一样（§2.79）。
            self._append_note_message(msg)
            return
        self._remember_image(msg)
        cursor = self._end_cursor()
        cursor.beginEditBlock()
        try:
            day = day_text(msg.timestamp)
            if self.show_date_divider and day != self._last_day:
                divider = self._date_divider_blocks(day)
                join = not self._doc_has_content
                self._write_blocks(cursor, "", divider, join_first=join)
                if join:
                    # ★ 空文档首块：先 `setBlockFormat` 再 `insertHtml` 时，格式会被
                    #   插入操作冲掉 —— 实测第一条日期是左对齐、后面的才居中。
                    #   插完再压一次（此时光标就在这一块里）。
                    cursor.setBlockFormat(divider[0][0])
                self._last_day = day
            self._write_blocks(
                cursor, msg.uid, self._blocks(msg, peer_name)
            )
            self._doc_has_content = True
        finally:
            cursor.endEditBlock()
        self._uids.add(msg.uid)
        self.scroll_to_bottom()

    def _date_divider_blocks(self, day: str):
        """``— 2026-10-25 —`` 一行（居中、弱化色）。

        不用原版那种深绿：它不是原版元素，做成"安静的提示"更像分隔线，
        也不跟"haha 21:41:26"抢注意力。
        """
        fmt = _block(top=_BLOCK_GAP, bottom=_BLOCK_GAP)
        fmt.setAlignment(Qt.AlignHCenter)
        return [(fmt, _span(f"— {html.escape(day)} —", color=self.palette.text_muted), "date")]

    def _note_blocks(self, msg: Message) -> list:
        """一条**历史里的本地提示**该长什么样（§2.79）。

        只有两种形态，因为落库时只有这两种：

        * ``note`` 非空 ⇒ 接收完成行（``text`` 是文件名、``note`` 是保存路径），
          连那行操作链接一起还原；
        * 其他 ⇒ 普通一行 ``ⓘ 文本``。

        落库的提示全是 ``kind="notice"``（蓝字 ⓘ）—— 黄色的失败提示本来就是
        "这一刻发生了什么"，不是记录，不进库。
        """
        if msg.note:
            return self._receive_done_blocks(msg.text, msg.note)
        return [
            (
                _block(top=_BLOCK_GAP),
                _span("ⓘ", color=_COLOR_NOTICE_ICON)
                + " "
                + _span(
                    html.escape(msg.text), color=_accent_pair(self.palette)[2]
                ),
                "system",
            )
        ]

    def _append_note_message(self, msg: Message) -> None:
        """把一条 ``kind == SYSTEM`` 的消息写进消息区（历史回放走这里）。"""
        if msg.uid in self._uids:
            return
        cursor = self._end_cursor()
        cursor.beginEditBlock()
        try:
            day = day_text(msg.timestamp)
            if self.show_date_divider and day != self._last_day:
                divider = self._date_divider_blocks(day)
                join = not self._doc_has_content
                self._write_blocks(cursor, "", divider, join_first=join)
                if join:
                    cursor.setBlockFormat(divider[0][0])
                self._last_day = day
            self._write_blocks(cursor, msg.uid, self._note_blocks(msg))
            self._doc_has_content = True
        finally:
            cursor.endEditBlock()
        self._uids.add(msg.uid)
        self.scroll_to_bottom()

    def append_system(self, text: str, *, kind: str = "notice") -> None:
        """追加一条系统提示行。

        原版系统提示是**蓝色**（上下线、闪屏振动、收发文件都是同一副面孔，
        唯独文件邀约那行是**暗红色**）。这里照抄：
        ``kind="notice"`` 蓝；``kind="file"`` / ``kind="warn"`` 用强调色
        （飞秋青皮肤下是暗红）。字号 9pt —— 原版系统行与正文同大。
        """
        color = (
            _accent_pair(self.palette)[2] if kind == "notice" else self.palette.accent
        )
        mark = {"warn": "⚠", "file": "📎"}.get(kind, "ⓘ")
        cursor = self._end_cursor()
        cursor.beginEditBlock()
        try:
            self._write_blocks(
                cursor,
                "",
                # §2.61：系统提示**不再单独缩到 9pt** —— 原版这几行
                # （「对方刚给您发送了一个闪屏振动.(时间 xx:xx:xx)」）跟正文同号
                # （墨迹 15px = 宋体 12pt）。以前缩成 9pt，在 12pt 的正文旁边
                # 看着像"另一套字"，也是"又小又丑"的一部分。这里不写 size，
                # 直接继承 `MessageView` 的默认字体（content_font）。
                [(_block(top=_BLOCK_GAP), _span(f"{mark} {html.escape(text)}", color=color), "system")],
            )
        finally:
            cursor.endEditBlock()
        self.scroll_to_bottom()

    # ---- 接收完成提示（§2.70 / §2.79）----

    def _receive_done_blocks(self, name: str, path: str) -> list:
        """「文件 X 接收完成， 保存路径： “…” 。」+ 那行四个操作链接。

        提示行和链接行**同时**是重开聊天窗时要还原的两块，所以抽成一处，
        实时渲染与历史回放共用（§2.79）。``path`` 为空时不出链接行
        （没有路径，"打开文件"点了也只能报错）。
        """
        text = receive_done_text(name, path)
        blocks = [
            (
                _block(top=_BLOCK_GAP),
                _span("ⓘ", color=_COLOR_NOTICE_ICON)
                + " "
                + _span(html.escape(text), color=_accent_pair(self.palette)[2]),
                "system",
            )
        ]
        if path:
            blocks.append(
                (_block(indent=_ACTION_INDENT), actions_html(path, self.palette), "actions")
            )
        return blocks

    def append_receive_done(self, task) -> None:
        """一个文件收完：在消息区留原版那两行。

        §2.79 起这两行**会进历史记录**（``ChatWindow.note_receive_done`` 落库），
        重开聊天窗由 :meth:`_append_note_message` 还原。
        """
        path = getattr(task, "local_path", "") or ""
        name = getattr(task.attachment, "name", "") or ""
        cursor = self._end_cursor()
        cursor.beginEditBlock()
        try:
            self._write_blocks(cursor, "", self._receive_done_blocks(name, path))
        finally:
            cursor.endEditBlock()
        self.scroll_to_bottom()

    def append_receive_all(self, tasks: list) -> None:
        """整批文件收完：原版那行「文件全部接收完成。 总共大小: … 平均速度:… 费时:…」"""
        if not tasks:
            return
        text = receive_all_text(tasks)
        cursor = self._end_cursor()
        cursor.beginEditBlock()
        try:
            self._write_blocks(
                cursor,
                "",
                [
                    (
                        _block(top=_BLOCK_GAP),
                        _span("ⓘ", color=_COLOR_NOTICE_ICON)
                        + " "
                        + _span(html.escape(text), color=_accent_pair(self.palette)[2]),
                        "system",
                    )
                ],
            )
        finally:
            cursor.endEditBlock()
        self.scroll_to_bottom()

    def reload_messages(self, messages: list[Message], peer_name: str) -> None:
        """清空并重新渲染一组消息（上翻加载历史、换肤时重刷都走这里）。

        为什么是"整段重建"而不是"往开头插入"：``QTextCursor.insertBlock``
        在文档首块处分割时，光标会落到**承载原有文本的那一块**上，要往正确的
        位置续写就得反复回退块号，边界情况一堆。重建每次都是纯追加，
        代价只是重排一次布局 —— 上百条消息量级下完全无感。
        """
        self.clear_all()
        for msg in messages:
            self.append_message(msg, peer_name)
        self.scroll_to_bottom()

    def update_message(self, msg: Message, peer_name: str) -> bool:
        """给一条已渲染的消息补状态行（目前只有"发送失败"）。

        返回 ``False`` 表示文档里没有这条消息，调用方应当改为追加。
        """
        if msg.uid not in self._uids:
            return False

        # 图片可能是"刚刚才下载完"才有本地路径的，这里重新记一次
        self._remember_image(msg)

        have = self._kinds_of(msg.uid)
        extra = [b for b in self._blocks(msg, peer_name) if b[2] not in have]
        if not extra:
            return True

        last = self._last_block_of(msg.uid)
        if last is None:
            return False

        cursor = QTextCursor(last)
        cursor.movePosition(QTextCursor.EndOfBlock)
        cursor.beginEditBlock()
        try:
            self._write_blocks(cursor, msg.uid, extra, join_first=True)
        finally:
            cursor.endEditBlock()
        self.scroll_to_bottom()
        return True

    def clear_all(self) -> None:
        self.clear()
        self._uids.clear()
        self._last_day = ""
        self._doc_has_content = False
        self.document().setDocumentMargin(8)

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _remember_image(self, msg: Message) -> None:
        """记下这条消息的图片本地路径（下载完成后才会有）。"""
        path = inline_image_path(msg)
        if path:
            self._image_paths[msg.uid] = path

    def fit_image_width(self, image: QImage) -> QImage:
        """把位图缩到聊天区宽度（不改比例，只缩不放）。

        ★ 1.9.28（§2.168）：以前是**固定上限 280**，于是原版发来的 1920 宽
        截图在聊天窗里被压成 280 宽的小方块 —— 用户的原话是「**大小被缩了**」。
        原版是把图铺到聊天区宽度，所以现在按**视口宽度**算；``_MAX_IMAGE_WIDTH``
        退化成"视口还没布局出来时的兜底最小宽度"（构造期 ``viewport().width()``
        可能只有 100 左右，纯按它算会把图缩成一条缝）。

        单独抽成方法是为了能直接量宽度（``tests/test_large_image_send.py``）；
        在 ``_register_image`` 里内联就只能在 HTML 文档里间接验，脆。

        ★★ 1.9.50（§2.203）：**这里算出来的宽度会被记住，窗口尺寸一变就重挂**。
        起因：开窗时加载历史的那几张图是在 ``viewport().width()`` 还没布局出来
        的时候挂进文档的（实测构造期视口 640、真正铺开 809），位图一旦挂上就
        定死 —— 用户看到的就是「**前两张图明显比后面的小**」。
        重挂逻辑见 :meth:`_refit_images`。
        """
        avail = max(_MAX_IMAGE_WIDTH, self.viewport().width() - 24)
        self._fit_width = avail
        if image.width() > avail:
            return image.scaledToWidth(avail, Qt.SmoothTransformation)
        return image

    def _refit_images(self) -> None:
        """窗口尺寸变了 → 按**当前**视口宽度重挂所有图片（§2.203）。

        为什么要重挂：位图是**先缩好再** ``addResource`` 的（滚动省重绘），
        一旦挂进文档尺寸就定死。开窗加载历史时视口还没铺开（实测 640 vs 809），
        那几张图就永远比后面的小一圈 —— 用户看到的是"前两张图被缩小了"。
        """
        avail = max(_MAX_IMAGE_WIDTH, self.viewport().width() - 24)
        if not self._image_paths or abs(avail - self._fit_width) < 24:
            return
        self._fit_width = avail
        changed = False
        for uid in list(self._image_paths):
            full = self.image_bitmap(uid)
            if full.isNull():
                continue
            scaled = (
                full.scaledToWidth(avail, Qt.SmoothTransformation)
                if full.width() > avail else full
            )
            self.document().addResource(
                QTextDocument.ImageResource, QUrl(IMAGE_SCHEME + uid), scaled
            )
            changed = True
        if changed:
            # 资源换了不会自己重排，必须把整篇标脏再排一次
            self.document().markContentsDirty(
                0, self.document().characterCount()
            )

    def resizeEvent(self, event) -> None:      # noqa: N802 - Qt 命名
        super().resizeEvent(event)
        if self._image_paths:
            self._refit_timer.start()

    def showEvent(self, event) -> None:        # noqa: N802 - Qt 命名
        super().showEvent(event)
        if self._image_paths:
            self._refit_timer.start()

    def _register_image(self, uid: str) -> bool:
        """把图片位图挂到文档上，``<img src="linximg:<uid>">`` 才显示得出来。

        ``QTextDocument`` 不认 ``data:image/png;base64,…``，只能走
        ``addResource(QTextDocument.ImageResource, …)``。
        缩放放在这里而不是 HTML 的 width 属性上：位图先缩再入库，
        滚动时省一大笔重绘开销。

        返回 ``False`` 表示这次挂不上（没有路径 / 解不出位图）—— 调用方
        必须退化成文件链接，**不能什么都不画**。这个返回值是 §2.41 加的：
        以前这里两个 ``return`` 都是静默的，于是"飞秋发来的 LZW 图存成
        .img、QImage 认不出、界面空空"这种情况，日志和界面都没有任何线索。
        """
        path = self._image_paths.get(uid)
        if not path:
            log.warning(tr("消息 %s 标了图片但没有本地路径，退化成文件链接"), uid[:8])
            return False
        image = self.image_bitmap(uid)
        if image.isNull():
            log.warning(tr("图片解不出位图，退化成文件链接：%s"), path)
            return False
        image = self.fit_image_width(image)
        self.document().addResource(
            QTextDocument.ImageResource, QUrl(IMAGE_SCHEME + uid), image
        )
        return True

    # ------------------------------------------------------------------
    # 对外：右键菜单要用到"这张图是谁、文件在哪、位图长什么样"
    # ------------------------------------------------------------------

    def image_path(self, uid: str) -> str:
        """这条消息图片的本地路径（没有就返回空串）。"""
        return self._image_paths.get(uid, "")

    def image_bitmap(self, uid: str) -> QImage:
        """这条消息图片的位图；解不出返回**空 QImage**（``isNull()`` 为真）。

        两条兜底都在这儿：历史记录里后缀是 ``.img`` 的（``QImage`` 按后缀选
        解码器，认不出）走 :func:`_load_image_any` 按内容再试一次，其中飞秋的
        ``LZW!`` 压缩图会就地解成位图。
        """
        path = self._image_paths.get(uid)
        if not path:
            return QImage()
        image = QImage(path)
        if image.isNull():
            image = _load_image_any(path)
        return image

    def image_uid_at(self, pos: QPoint) -> str:
        """``pos``（视口坐标）落在图片上时返回该消息 uid，否则空串。

        ★★ 1.9.51（§2.204）：**改成"位置 + 画出来的矩形"双判据**。用户报
        「无论单聊还是群聊，都很难选中消息区的图片」—— 双击群图更是常常没反应。

        原因：``cursorForPosition`` 对**内联图片**返回的是**离点击点最近的那个
        字符位置**，点在大图中间时返回的是图片**后面**那个位置（通常是段落符），
        于是 ``characterAt(index) == U+FFFC`` 直接不成立 ⇒ 只有图左边缘一条
        窄缝能命中。单聊窗图小、恰好容易点中，所以"单聊看起来是好的"。

        现在的判据：
          1. 候选位置是 ``index`` 或 ``index-1``（点击点只会落在这两个字符附近）；
          2. 该位置确实是**我们的** ``linximg:`` 图片对象；
          3. 点位落在**这张图画出来的矩形**里（``cursorRect`` 拿左上角 + 资源尺寸）。
        第 3 条同时挡住"点在图下方空白也上报图片格式"的老坑（段落符）。
        """
        doc = self.document()
        index = self.cursorForPosition(pos).position()
        for idx in (index, index - 1):
            uid = self._image_char_at(idx)
            if uid and self._point_in_image(pos, idx, uid):
                return uid
        return ""

    def _image_char_at(self, index: int) -> str:
        """位置 ``index`` 上是我们的图片对象时返回 uid，否则空串。"""
        doc = self.document()
        if index < 0 or index >= doc.characterCount():
            return ""
        if doc.characterAt(index) != "\ufffc":
            return ""
        # ★★ 1.9.59（§2.213）：`charFormat()` 返回的是**光标前一个字符**的格式，
        #   所以要取 `index` 这个字符自己的格式，光标必须落在 `index + 1`。
        #   以前落在 `index` ⇒ 拿到的是**前一个字符**（常常是消息头里的文字），
        #   于是"收到的图"永远判不出图片格式 → 完全点不中、双击没反应。
        cursor = QTextCursor(doc)
        cursor.setPosition(min(index + 1, doc.characterCount()))
        fmt = cursor.charFormat()
        if not fmt.isImageFormat():
            return ""
        name = QTextImageFormat(fmt).name()
        if not name.startswith(IMAGE_SCHEME):
            return ""
        return name[len(IMAGE_SCHEME):]

    def _point_in_image(self, pos: QPoint, index: int, uid: str) -> bool:
        """点位是否落在这张图片**画出来的矩形**里。

        量不出尺寸时返回 ``True``（宁可宽松，也不能让图彻底点不动）。
        """
        doc = self.document()
        cursor = QTextCursor(doc)
        cursor.setPosition(index)
        caret = self.cursorRect(cursor)          # 图片左边缘那条光标

        # ★★ 1.9.57（§2.211）：宽度用**文档里实际排出来的**宽度，而不是资源尺寸。
        #   1.9.53 加了"窗口变化就把位图重挂一遍"（`_refit_images`），但
        #   `markContentsDirty` 不保证图片按新尺寸重排 —— 于是"画出来的宽"
        #   和"资源里的宽"会不一致，用资源尺寸算矩形就会**点不中右半边**，
        #   表现正是"群聊图片又变得很难选中、双击没反应"。
        #   现在取图片后面那个字符的光标位置：两者横坐标之差就是**排版宽度**。
        width = 0
        if index + 1 < doc.characterCount():
            after = QTextCursor(doc)
            after.setPosition(index + 1)
            width = self.cursorRect(after).left() - caret.left()
        if width <= 0:                            # 行尾/量不出来时回退到资源尺寸
            res = doc.resource(
                QTextDocument.ImageResource, QUrl(IMAGE_SCHEME + uid)
            )
            width = res.width() if hasattr(res, "width") else 0
        height = caret.height()                   # 内联图片撑起的行高 = 画出来的高
        if width <= 0 or height <= 0:
            return True
        return QRect(caret.left(), caret.top(), width, height).contains(pos)

    # ------------------------------------------------------------------
    # 拖出保存（§2.44）
    # ------------------------------------------------------------------

    def drag_file_path(self, uid: str) -> str:
        """拖出去该落下**哪个文件**；没有可用文件就返回空串。

        正常情况下就是消息自己的落盘文件。两种情况要重编码成临时 PNG：

          * ``.img`` —— 飞秋发来的 LZW 压缩图（资源管理器/看图器都打不开）；
          * 其它不在系统图片白名单里的后缀。

        反过来 GIF 要**原样**拖源文件：重编码会丢掉动画。
        """
        path = self._image_paths.get(uid, "")
        if not path or not os.path.isfile(path):
            return ""
        if os.path.splitext(path)[1].lower() in _DRAG_KEEP_EXTS:
            return path
        cached = self._drag_cache.get(uid, "")
        if cached and os.path.isfile(cached):
            return cached
        image = self.image_bitmap(uid)
        if image.isNull():
            return ""
        if not self._drag_dir:
            # 一次性临时目录：**不主动删** —— 拖动落地的路径随时可能被系统
            # 延迟读取，删早了会得到 0 字节文件；交给系统临时目录回收。
            self._drag_dir = tempfile.mkdtemp(prefix="linx-drag-")
        name = os.path.splitext(os.path.basename(path))[0] + ".png"
        out = os.path.join(self._drag_dir, name)
        if not image.save(out, "PNG"):
            return ""
        self._drag_cache[uid] = out
        return out

    def image_drag_mime(self, uid: str):
        """构造拖出用的 ``QMimeData``（本地文件 URL）；没东西可拖返回 ``None``。"""
        path = self.drag_file_path(uid)
        if not path:
            return None
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(path)])
        mime.setText(path)  # 拖进输入框/记事本至少能看到路径
        return mime

    def start_image_drag(self, uid: str) -> bool:
        """真正发起一次拖放。返回 ``False`` 表示这张图没有可用文件。"""
        mime = self.image_drag_mime(uid)
        if mime is None:
            return False
        drag = QDrag(self)
        drag.setMimeData(mime)
        image = self.image_bitmap(uid)
        if not image.isNull():
            # 跟手的缩略图（太大反而挡视线）
            if image.width() > 96 or image.height() > 96:
                image = image.scaled(
                    96, 96, Qt.KeepAspectRatio, Qt.SmoothTransformation
                )
            pixmap = QPixmap.fromImage(image)
            drag.setPixmap(pixmap)
            drag.setHotSpot(pixmap.rect().center())
        drag.exec(Qt.CopyAction)  # 拖到外部一律是"复制一份"
        return True

    # ---- 鼠标：拖出保存 ----

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if event.button() == Qt.LeftButton:
            self._press_pos = event.position().toPoint()
            self._press_image_uid = self.image_uid_at(self._press_pos)
        else:
            self._press_image_uid = ""
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        uid = self._press_image_uid
        threshold = QApplication.startDragDistance()
        if (
            uid
            and event.buttons() & Qt.LeftButton
            and (event.position().toPoint() - self._press_pos).manhattanLength()
            >= threshold
        ):
            # 立刻清标记：拖完松手还可能再来几个 move，不能重复发起
            self._press_image_uid = ""
            if self.start_image_drag(uid):
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        self._press_image_uid = ""
        super().mouseReleaseEvent(event)

    # ---- 双击看图（§2.170）----

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        """**双击图片** = 「查看和编辑图片内容」（单聊窗、群聊窗共用这一处）。

        ★ 1.9.29（§2.170）：用户明确要求「单聊和群聊都加入双击接收区图片进入
        查看和编辑图片内容」—— §2.42 当年删掉的正是这条路径（理由是双击会
        干扰选词）。现在**只加双击、不加图片下面那行"温馨提醒"**：

          * 命中判定与拖出共用 :meth:`image_uid_at`，**必须真的落在图上**。
            QTextBrowser 的段落符也上报图片格式，只查 ``isImageFormat()``
            会把"点在图下方空白"也当成图；
          * 点在文字上照旧走基类的选词，不冲突；
          * 放在 ``MessageView`` 里而不是各窗口各接一次 —— 群聊窗与单聊窗用的
            是同一个视图，写在这儿两边必然都有（§2.164 的教训：只修一边）。
        """
        if event.button() == Qt.LeftButton:
            uid = self.image_uid_at(event.position().toPoint())
            if uid:
                if self.open_image_viewer(uid):
                    event.accept()
                    return
        super().mouseDoubleClickEvent(event)

    def open_image_viewer(self, uid: str) -> bool:
        """打开「查看和编辑图片内容」窗口，返回是否真的打开了。

        返回 ``False``（没有这张图的路径 / 位图读不出来）时调用方**要让双击
        继续走默认行为**，不能把事件吞掉 —— 否则用户双击一张坏图会"毫无反应"。
        """
        if not uid or not self._image_paths.get(uid):
            return False
        if self.image_bitmap(uid).isNull():
            return False
        from .message_menu import show_image_content

        show_image_content(uid, self, self.window())
        return True

    def _image_link(self, uid: str) -> str:
        """图片显示不出来时的兜底：一行可点击的文件链接。"""
        path = self._image_paths.get(uid) or ""
        name = os.path.basename(path) or "图片文件"
        color = self.palette.primary_dark
        if not path or not os.path.exists(path):
            # §2.61：兜底链接跟正文同号（原来缩到 9pt，在 12pt 正文里像脚注）。
            return _span(tr('🖼 {0}（文件不在了）').format(html.escape(name)), color=self.palette.text_muted)
        href = QUrl.fromLocalFile(path).toString()
        return (
            f'<a href="{href}" style="color:{color};text-decoration:none">'
            f"🖼 {html.escape(name)}</a>"
            + _span("（图片格式无法显示，点一下在文件夹里定位）", color=self.palette.text_muted, size=9)
        )

    def _end_cursor(self) -> QTextCursor:
        cursor = QTextCursor(self.document())
        cursor.movePosition(QTextCursor.End)
        return cursor

    def _blocks(self, msg: Message, peer_name: str):
        return message_blocks(msg, peer_name, self.palette, self.self_name)

    def _write_blocks(
        self,
        cursor: QTextCursor,
        uid: str,
        blocks: list[tuple[QTextBlockFormat, str, str]],
        *,
        join_first: bool = False,
    ) -> None:
        """在 ``cursor`` 处写一组块。

        ``join_first=True`` 时第一块复用当前块（不另起段落）—— 追加到空文档、
        或往已有块下面续写状态行时用。
        """
        for index, (fmt, markup, kind) in enumerate(blocks):
            if kind == "image" and not self._register_image(uid):
                # 挂不上位图就退化成文件链接 —— 用户至少还能点开看，
                # 而不是对着一片空白猜"图是不是没收到"。
                markup = self._image_link(uid)
            if index == 0 and join_first:
                cursor.setBlockFormat(fmt)
            else:
                cursor.insertBlock(fmt)
            cursor.insertHtml(markup)
            block = cursor.block()
            if block is not None and block.isValid() and uid:
                tag = block.userData()
                if isinstance(tag, _BlockTag) and tag.uid == uid:
                    tag.kinds.add(kind)
                else:
                    block.setUserData(_BlockTag(uid, kind))

    def _kinds_of(self, uid: str) -> set[str]:
        kinds: set[str] = set()
        block = self.document().firstBlock()
        while block.isValid():
            tag = block.userData()
            if isinstance(tag, _BlockTag) and tag.uid == uid:
                kinds |= tag.kinds
            block = block.next()
        return kinds

    def _last_block_of(self, uid: str):
        found = None
        block = self.document().firstBlock()
        while block.isValid():
            tag = block.userData()
            if isinstance(tag, _BlockTag) and tag.uid == uid:
                found = block
            block = block.next()
        return found

    def scroll_to_bottom(self) -> None:
        bar = self.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _on_anchor(self, url: QUrl) -> None:
        """点链接：附件地址 → 在文件管理器里定位；``linxact:`` → 执行操作。"""
        if url.scheme() == ACTION_SCHEME:
            action, path = decode_action_url(url)
            # ★ 1.8.7：群消息头「对话」链接 —— path 装的是发送方 IP。
            if action == "chat":
                if path:
                    self.chatRequested.emit(path)
                return
            self._run_file_action(action, path)
            return
        path = url.toLocalFile()
        if path:
            reveal_in_file_manager(path)

    def _confirm_delete(self, path: str) -> bool:
        """永久删除前的确认。抽成方法是为了测试能替换掉（离屏测试不能弹模态框）。"""
        answer = QMessageBox.question(
            self.window(),
            tr("永久删除"),
            tr('确定永久删除吗？此操作不可恢复。\n\n{0}').format(path),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _run_file_action(self, action: str, path: str) -> None:
        """执行接收完成那行的四个链接之一。

        结果回显成一条系统行 —— 删成功、删失败、文件早已不在都要说话，
        不能点了没反应（打包版没有控制台，静默等于 bug）。
        """
        path = path or ""
        name = os.path.basename(path) or path
        if not path:
            self.append_system(tr("这个文件没有保存路径。"), kind="warn")
            return
        if action in ("open", "reveal"):
            if not os.path.exists(path):
                self.append_system(tr('文件已经不在了：{0}').format(path), kind="warn")
                return
            if action == "open":
                QDesktopServices.openUrl(QUrl.fromLocalFile(path))
            else:
                reveal_in_file_manager(path)
            return
        if action == "delete":
            ok, why = move_to_trash(path)
            if ok:
                self._note_and_request_persist(tr('已把 {0} 移到回收站。').format(name))
            else:
                self.append_system(tr('移到回收站失败：{0}').format(why), kind="warn")
            return
        if action == "purge":
            if not os.path.exists(path):
                self.append_system(tr('文件已经不在了：{0}').format(path), kind="warn")
                return
            if not self._confirm_delete(path):
                return
            ok, why = delete_forever(path)
            if ok:
                self._note_and_request_persist(tr('已永久删除 {0}。').format(name))
            else:
                self.append_system(tr('永久删除失败：{0}').format(why), kind="warn")

    def _note_and_request_persist(self, text: str) -> None:
        """写一行提示，并要求上层落库（§2.79）。

        删除/移到回收站是"用户确实做过一件事"，重开聊天窗还应该看得见；
        失败的提示（warn）**不落库** —— 那是这一刻的错误回显，不是记录。
        """
        self.append_system(text)
        self.notePersistRequested.emit(text)

    def content_height(self) -> int:
        """文档内容高度（上翻加载后用来保持视觉位置）。"""
        return int(self.document().size().height())

    # ------------------------------------------------------------------
    # 外观
    # ------------------------------------------------------------------

    def apply_palette(self, palette: Palette, self_name: Optional[str] = None) -> None:
        """换肤。

        已写入的字符颜色是**静态色值**（插进文档时就固化了），光换 palette
        不会让老消息变色，需要调用方重新渲染一遍内容。
        """
        self.palette = palette
        if self_name:
            self.self_name = self_name
        self.viewport().update()


__all__ = ["MessageView", "message_blocks", "message_head", "head_color"]
