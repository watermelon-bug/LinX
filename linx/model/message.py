"""消息与传输任务数据模型。"""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Iterable, Optional

from ..protocol.attachment import Attachment
from ..protocol.richtext import FontSpec, Run, split_runs, strip_markup


#: 认作"图片"的扩展名（截图存的是 PNG）
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}


def is_image_name(name: str) -> bool:
    """文件名看着像图片吗（只看扩展名）。"""
    return os.path.splitext(name or "")[1].lower() in IMAGE_EXTENSIONS


def looks_like_inline_image(attachments: Iterable[Attachment], text: str = "") -> bool:
    """这条带附件的消息是不是**内嵌图片**（截图）。

    判定：**正好一个**图片附件 **且**没有正文。
    "正好一个"是刻意的：截图永远只发一张；多图或带说明文字的一律当普通文件，
    走右上「要接收的文件」让用户自己决定（§2.12 的行为不变）。

    为什么靠**扩展名**而不是新造一种报文：IPMSG 的附件条目是定死的 4 段
    （序号/名/大小/属性，§2.5），往属性位里塞自定义 bit 有被原版飞秋整条
    丢弃的风险。扩展名是纯本地判定，对端完全不受影响 —— 原版飞秋发来的
    图片我们照样能认出来。
    """
    atts = list(attachments)
    if len(atts) != 1:
        return False
    if (text or "").strip():
        return False
    return is_image_name(atts[0].name)


def inline_image_path(msg: "Message") -> str:
    """消息里可直接显示的图片本地路径；没有就返回空串。

    发出的图自带 ``local_path``（就是刚截的那张），
    收到的图要等下载完才有。
    """
    if msg.kind != MessageKind.IMAGE:
        return ""
    for att in msg.attachments:
        path = att.local_path or ""
        if path and os.path.exists(path):
            return path
    return ""


class Direction(str, Enum):
    IN = "in"
    OUT = "out"


class MessageKind(str, Enum):
    TEXT = "text"
    """纯文本"""

    FILE = "file"
    """文件/文件夹"""

    KNOCK = "knock"
    """窗口抖动"""

    IMAGE = "image"
    """内嵌图片（飞秋截图发送）"""

    SYSTEM = "system"
    """系统提示（上下线等本地生成，不发送）"""


class MessageState(str, Enum):
    DRAFT = "draft"
    SENT = "sent"
    """已发出，等待回执"""

    ACKED = "acked"
    """已收到对方 RECVMSG 回执"""

    READ = "read"
    """对方已读（READMSG）"""

    FAILED = "failed"
    SEND_LATER = "send_later"
    """对方离线，进入"在线自动发送"队列"""


@dataclass
class Message:
    """一条聊天消息。"""

    peer_ip: str
    text: str = ""
    direction: Direction = Direction.IN
    kind: MessageKind = MessageKind.TEXT
    state: MessageState = MessageState.ACKED

    #: 对应协议的报文序号，用于回执匹配
    packet_no: int = 0
    peer_name: str = ""
    peer_host: str = ""

    #: 发送失败原因（``state == FAILED`` 时有值），用于提示用户
    error: str = ""

    attachments: list[Attachment] = field(default_factory=list)
    timestamp: float = field(default_factory=time.time)

    #: 本地唯一 ID，用于界面去重与数据库主键
    uid: str = field(default_factory=lambda: uuid.uuid4().hex)

    #: 消息字体/颜色（飞秋支持文本富格式）  [RE]
    font_family: str = ""
    font_size: int = 0
    font_color: str = ""

    #: 原始正文（含 ``{/font;...;}`` 富文本标记）。没有标记时为空串。  [RE]
    #:
    #: 存原文而不是存"解析结果"是刻意的：解析规则以后若被真机实验修正，
    #: 老记录只要重新解析就对了，不必做数据迁移。
    rich_source: str = ""

    #: 这条消息是不是**多人发送**（原版「与多人对话」群发出去的）。
    #:
    #: ★ 1.9.5（§2.144）：报文 option 的 ``MULTICASTOPT (0x800)`` 置位就是它。
    #: 证据是 ``feiq.exe`` 渲染消息头的那段代码::
    #:
    #:     mov ecx, [obj+0x10c]      ; 报文 option（32 位）
    #:     and ecx, 0x800            ; MULTICASTOPT
    #:     je  skip
    #:     push "(多人发送)"          ; 0xE78698，GBK 半角括号
    #:     call CString::operator+=
    #:   skip:
    #:
    #: 所以接收方要在消息头后面补 `` (多人发送)``；**发出方自己也显示**
    #: （原版收发走同一段渲染代码）。
    multicast: bool = False

    #: ``kind == SYSTEM`` 时这条本地提示的附加信息（§2.79）。
    #:
    #: 目前只有「文件 X 接收完成」用得上：``text`` 存**文件名**、``note`` 存
    #: **保存路径**，重开聊天窗才能把文件名和路径原样再拼回去（顺带决定要不要
    #: 补那行「打开文件 / 打开所在文件夹 / 删除 / 永久删除」）。
    #: 普通提示（已开始接收、全部完成、已删除…）``note`` 恒为空串。
    note: str = ""

    #: :attr:`rich_runs` 的缓存，惰性构造
    _rich_runs: Optional[list[Run]] = field(default=None, repr=False, compare=False)

    @property
    def rich_runs(self) -> list[Run]:
        """正文的富文本分段；没有富文本时返回空列表（调用方按纯文本渲染）。"""
        if self._rich_runs is None:
            self._rich_runs = split_runs(self.rich_source) if self.rich_source else []
        return self._rich_runs

    def rich_font(self) -> Optional[FontSpec]:
        """首个富文本标记描述的字体；没有则 ``None``。"""
        for run in self.rich_runs:
            if run.spec is not None:
                return run.spec
        return None

    @property
    def has_attachment(self) -> bool:
        return bool(self.attachments)

    def preview(self, limit: int = 60) -> str:
        """用于会话列表的简短预览。"""
        if self.kind == MessageKind.KNOCK:
            base = "[窗口抖动]"
        elif self.has_attachment:
            names = "、".join(a.name for a in self.attachments[:2])
            base = f"[文件] {names}"
        else:
            # 正文里若混进了富文本标记，预览不能把标记当内容显示出来
            base = strip_markup(self.text) if "{/font;" in self.text else self.text
        base = base.replace("\n", " ").strip()
        return base[:limit] + ("…" if len(base) > limit else "")


class TransferState(str, Enum):
    PENDING = "pending"
    """已协商，等待建立 TCP"""

    ACTIVE = "active"
    PAUSED = "paused"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class TransferTask:
    """一个文件传输任务（收或发）。

    飞秋/飞鸽的传输是"一文件一 TCP 连接"，因此每个附件一条任务记录。
    """

    peer_ip: str
    attachment: Attachment
    direction: Direction
    state: TransferState = TransferState.PENDING

    transferred: int = 0
    started_at: float = 0.0
    finished_at: float = 0.0
    error: str = ""

    #: 目标/来源本地路径
    local_path: str = ""

    #: 协商用的报文序号与文件号
    packet_no: int = 0
    file_id: int = 0
    listen_port: int = 0

    uid: str = field(default_factory=lambda: uuid.uuid4().hex)

    @property
    def total(self) -> int:
        return max(self.attachment.size, 0)

    @property
    def percent(self) -> float:
        if self.total <= 0:
            return 100.0 if self.state == TransferState.DONE else 0.0
        return min(100.0, self.transferred * 100.0 / self.total)

    @property
    def speed_bps(self) -> float:
        """平均速率（字节/秒）。"""
        span = (self.finished_at or time.time()) - self.started_at
        if span <= 0 or self.transferred <= 0:
            return 0.0
        return self.transferred / span

    def describe_speed(self) -> str:
        bps = self.speed_bps
        if bps <= 0:
            return "-"
        if bps < 1024:
            return f"{bps:.0f} B/s"
        if bps < 1024 * 1024:
            return f"{bps / 1024:.1f} KB/s"
        return f"{bps / 1024 / 1024:.1f} MB/s"

    @property
    def eta_seconds(self) -> float:
        """剩余时间（秒）—— 官网 2012-07-16 版列的"传输剩余时间"。

        按**平均速率**外推：``剩余字节 / 已用平均速率``。用平均速率而不是瞬时
        速率，是为了让数字稳定 —— 瞬时速率每个块都在跳，读出来的剩余时间会
        跟着狂抖，反而没法看。

        推不出来时返回 ``0``（已完成 / 还没开始传 / 不知道总大小），
        由 :meth:`describe_eta` 统一显示成 ``-``。
        """
        if self.state == TransferState.DONE or self.total <= 0:
            return 0.0
        remaining = self.total - self.transferred
        if remaining <= 0:
            return 0.0
        bps = self.speed_bps
        if bps <= 0:
            return 0.0
        return remaining / bps

    def describe_eta(self) -> str:
        """人类可读的剩余时间（``1 时 05 分`` / ``3 分 07 秒`` / ``12 秒`` / ``-``）。"""
        seconds = self.eta_seconds
        if seconds <= 0:
            return "-"
        total = int(seconds + 0.5)
        if total < 60:
            return f"{total} 秒"
        minutes, sec = divmod(total, 60)
        if minutes < 60:
            return f"{minutes} 分 {sec:02d} 秒"
        hours, minute = divmod(minutes, 60)
        return f"{hours} 时 {minute:02d} 分"


@dataclass
class PendingOffer:
    """**尚未决定**"接收 / 拒收"的文件邀约。

    原版飞秋收到文件邀约时**不弹模态框**，而是把邀约挂进聊天窗右侧的
    「要接收的文件」列表，由用户在那里点「接收 / 全部接收 / 另存 / 全部另存 /
    拒收」。

    注意列表是**一个文件一行**（原版如此，也才能只收其中几个），所以面板里的
    行数据是 ``(PendingOffer, Attachment)`` 二元组 —— 本对象代表"这一批"，
    某一行的"哪一个"是那个 ``Attachment``。处理掉的附件会从
    :attr:`attachments` 里摘掉，**一个不剩才算这条邀约处理完**。

    与 :class:`TransferTask` 的区别：``TransferTask`` 是**已经开始**的传输
    （有方向、有进度、有本地路径）；``PendingOffer`` 只是一个待决策的邀约，
    用户点了"接收"之后才会派生出若干 ``TransferTask``。
    """

    peer_ip: str
    attachments: list[Attachment] = field(default_factory=list)

    #: 协商用的报文序号 —— 接收 / 拒收时要原样回给对端
    packet_no: int = 0
    received_at: float = field(default_factory=time.time)

    def summary(self) -> str:
        """像原版那样的一句话提示，用于消息区。

        原版原文形如 ``PC 给您发送了 1 个文件(夹),请在右侧接收.时间 23:33:59.``
        —— 这里只生成后半句，发送者与时间由调用方拼（它才知道昵称与时钟）。

        「文件(夹)」**照抄原版**：即使这条邀约里全是普通文件，飞秋也这么写。
        按内容改写成"文件 / 文件夹"反而会和截图对不上。
        """
        return f"给您发送了 {len(self.attachments)} 个文件(夹),请在右侧接收."


@dataclass
class Conversation:
    """一个会话（与某个对端的消息流）。"""

    peer_ip: str
    messages: list[Message] = field(default_factory=list)

    #: 未读数
    unread: int = 0
    last_active: float = 0.0

    #: 对方正在输入（IPMSG_SENDINPUTING）  [OBS]
    peer_typing: bool = False

    def append(self, msg: Message) -> None:
        self.messages.append(msg)
        self.last_active = msg.timestamp
        if msg.direction == Direction.IN and msg.kind != MessageKind.SYSTEM:
            self.unread += 1

    def mark_read(self) -> None:
        self.unread = 0

    def last_message(self) -> Optional[Message]:
        return self.messages[-1] if self.messages else None
