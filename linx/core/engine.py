"""``LinxEngine`` —— 复写版的核心引擎。

引擎的职责是把三个互不认识的部件缝在一起：

    LinxService (UDP 协议)  ←→  LinxEngine  ←→  FileServer / FileReceiver (TCP)
                                    ↓
                                 History (SQLite)

它**不依赖任何 GUI 库**，因此可以：

  * 在服务器上作为无头守护进程跑（只收发文件）；
  * 在单元测试里用两个实例互相收发，验证协议正确性；
  * 被任何 UI 框架（PySide6 / tkinter / Web）复用。

线程模型
--------
UDP 接收与 TCP 收发都在各自的守护线程里跑，引擎的回调可能在任意线程被调用。
回调通过 :class:`EngineCallbacks` 统一分发，并且**吞掉回调自身的异常**——
一个 UI 侧的 bug 不应该把网络线程带崩。UI 层负责把回调切回主线程。

文件落盘策略
------------
1. 收到邀约 → 回调 ``file_offer``，由上层决定接不接（或由设置自动接受）；
2. 接受后：先发 UDP ``GETFILEDATA`` 通知对方，再开 TCP 拉数据；
3. 数据先写 ``<目标>.part``，长度校验通过后 ``os.replace`` 原子改名；
4. 同名文件自动追加 ``(1)``，绝不覆盖用户已有文件。
"""

from __future__ import annotations

import logging
import os
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

from ..model import share_proto
from ..net.subnet import SubnetScanConfig, SubnetScanner, format_range, parse_range
from ..model import groups as groups_mod
from ..model import share as share_io
from ..model.message import (
    Conversation,
    Direction,
    Message,
    MessageKind,
    MessageState,
    PendingOffer,
    TransferState,
    TransferTask,
    is_image_name,
)
from ..model.peer import Peer
from ..net.service import ACK_SWEEP_INTERVAL, LinxService
from ..net.transport import primary_mac

#: 群成员身份上报的周期（秒）。原版实测**每 5 秒**广播一轮所有群的 ``C6``，
#: 对端靠它把发送者累积进成员表（§2.90 ⑪）。太慢会看到成员列表长时间是空的，
#: 太快会给局域网刷无谓的组播。
GROUP_PRESENCE_INTERVAL = 5.0

#: 同一个对端两次**窗口抖动**之间的最小间隔（秒）。原版就是这个数：
#: 用户实测截图里连点三次 → 第一行「您给对方发送了一个闪屏振动。」，
#: 后两行都是「您不能频繁地发送闪屏振动。」（§2.184）。
KNOCK_MIN_INTERVAL = 15.0
from ..net.transfer import (
    LIMIT_RANGE,
    FileReceiver,
    FileServer,
    unique_relative_path,
)
from ..protocol import dirpack
from ..protocol import group_message as gmsg
from ..protocol.attachment import (
    Attachment,
    describe_local_path,
)
from ..protocol.constants import ABSENCE_STATES, DEFAULT_PORT, Command
from ..protocol.inline_image import new_transfer_id, split_marker
from ..store.config import Settings, image_write_dir
from ..store.history import History

log = logging.getLogger("linx.engine")


def ip_rank(ip: str) -> tuple:
    """挑"我这台机器对外用哪个地址"的优先级（越小越优先）。

    实测本机 ``service._local_ips`` 有 8 个地址，按字符串排序第一个是
    ``169.254.107.164``（APIPA 链路本地地址）—— 拿它当"我的 IP"，
    界面和会话 key 都会跑偏。

    排序：真实内网段（10/8、172.16-31、192.168）→ 其它非回环非 APIPA →
    APIPA → 回环。

    ★ 1.9.61（§2.215）：**必须只有这一份实现**。以前"与多人对话"里有一份
    （`multi_chat._ip_rank`）、主界面 `self_peer()` 又是另一套（直接取
    `transport.interfaces` 里第一个非回环），两边挑出来的 IP 可能不同 ⇒
    发给自己时消息落在 A 会话，而"自己"聊天窗监听的是 B ⇒ **看起来没收到**。
    """
    parts = str(ip).split(".")
    try:
        first, second = int(parts[0]), int(parts[1])
    except (IndexError, ValueError):
        return (3, str(ip))
    if first == 127:
        return (4, str(ip))
    if first == 10 or (first == 172 and 16 <= second <= 31) or (
        first == 192 and second == 168
    ):
        return (0, str(ip))
    if first == 169 and second == 254:
        return (2, str(ip))
    return (1, str(ip))


def resume_min_bytes(settings: Settings) -> int:
    """把"断点续传阈值"从 KB 换成字节（``0`` = 不限大小）。

    放在模块级、被**两处**共用：① 接收侧"失败要不要留 ``.part``"
    （``FileReceiver.resume_min_bytes``）；② "要不要从这个 ``.part`` 接着下"
    （:meth:`LinxEngine._resume_offset`）。两处各写一遍换算迟早会漂移，
    而它们一旦不一致就会出现"留了断点却没人用"或者"续传到一半发现断点被删了"。
    """
    return max(0, int(getattr(settings, "resume_threshold_kb", 0) or 0)) * 1024



# --------------------------------------------------------------------------
# 回调集合
# --------------------------------------------------------------------------


@dataclass
class EngineCallbacks:
    """引擎事件回调。

    全部可选；未实现的回调等价于"忽略该事件"。
    所有回调都在引擎的工作线程中被调用，实现方需自行处理线程切换。
    """

    peer_online: Optional[Callable[[Peer], None]] = None
    peer_offline: Optional[Callable[[Peer], None]] = None
    peer_updated: Optional[Callable[[Peer], None]] = None

    message: Optional[Callable[[Message], None]] = None
    """收到或发出了一条消息（含回执导致的状态变化）"""

    typing: Optional[Callable[[str, bool], None]] = None
    """对方正在输入 / 停止输入"""

    open_chat: Optional[Callable[[str, str], None]] = None
    """对方双击我们（``OPEN_YOU`` 0x77）：(对方 IP, 报头名字)"""

    file_offer: Optional[Callable[[str, list[Attachment], int], None]] = None
    """收到文件邀约（对方 IP, 附件清单, 原报文号）"""

    transfer: Optional[Callable[[TransferTask], None]] = None
    """传输进度或状态变化"""

    share_list: Optional[Callable[[str, list], None]] = None
    """收到对方的共享文件清单（对方 IP, 条目列表）—— §2.83 / §2.84"""

    share_error: Optional[Callable[[str, str], None]] = None
    """对端拒绝/要求密码（对方 IP, 错误码）—— §2.84。

    错误码是原版那三种之一（:data:`linx.model.share_proto.ERR_INPUT_PASSWORD` /
    `ERR_PASSWORD_WRONG` / `ERR_PASSWORD_TIP`），界面据此决定弹密码框还是只提示。
    """

    groups_changed: Optional[Callable[[dict], None]] = None
    """自动建了一个群 / 群成员有变化（参数是那个群）。

    **界面必须把它落盘**：群表在 ``settings.chat_groups`` 里，而引擎不持有
    ``SettingsManager``（它只有 Settings 对象），不会自己触发保存。§2.82
    """

    group_invite: Optional[Callable[[object, str], None]] = None
    """收到别人的**加群邀请**（:class:`~linx.protocol.group_invite.GroupInvite`, 对方IP）。

    ★ 引擎**不自动入群**：入不入是用户点"接受/拒绝"决定的，引擎只负责把
    解析好的邀请递上去（§2.90）。界面对着它弹框、点"接受"再调
    :meth:`LinxEngine.accept_group_invite`。
    """

    log: Optional[Callable[[str], None]] = None
    """引擎自己产生的日志（群共享、目录传输、协议判定……）。"""

    ui_log: Optional[Callable[[str], None]] = None
    """**只给界面看**的日志 —— 网络层/传输层自己那一份。

    ★ 1.8.30：``Service.log()`` / ``FileTransfer.log()`` 都是**双写**的
      （``log.info`` 进文件 + ``on_log`` 通知界面）。如果把它们的 ``on_log``
      接到和引擎一样的 ``log`` 回调上、而那个回调又负责写文件，同一条消息
      就会在 ``linx.log`` 里出现两遍（实测：0x9A 那几行每条都双份）。
      所以网络层的通知走这一路：**只递界面，不再记一遍**。
      没设时退回 ``log``（headless / 测试仍然看得到）。
    """

    def emit(self, name: str, *args: object) -> None:
        """安全分发：回调抛异常只记日志，不影响网络线程。"""
        fn = getattr(self, name, None)
        if fn is None:
            return
        try:
            fn(*args)
        except Exception:  # noqa: BLE001 - 故意兜住所有异常
            log.exception("回调 %s 执行失败", name)


# --------------------------------------------------------------------------
# 引擎
# --------------------------------------------------------------------------


class LinxEngine:
    """飞秋协议引擎。"""

    def __init__(
        self,
        settings: Settings,
        *,
        history: Optional[History] = None,
        callbacks: Optional[EngineCallbacks] = None,
        host_name: Optional[str] = None,
    ) -> None:
        self.settings = settings
        self.callbacks = callbacks or EngineCallbacks()
        self.history = history if history is not None else History()

        self._port = int(settings.port or DEFAULT_PORT)

        # ---- 协议服务 ----
        # host_name 可覆盖：主机名被改成奇怪的值时仍然需要能正常广播，
        # 同时也让"同一台机器跑两个实例互相收发"的集成测试成为可能。
        # ★ 1.8.24（§2.113）：SenderName 走 ``display_name``（用户名→登录名），
        #   ``login_name`` 才是真正的系统账号。以前两处都填 ``settings.user_name``，
        #   等于告诉全网络"我的登录名就是我的昵称"，原版那边也就无从区分。
        self.service = LinxService(
            user_name=settings.display_name,
            host_name=host_name,
            login_name=settings.login_name,
            port=self._port,
            group=settings.group,
            auto_reply=settings.auto_reply_text if settings.use_auto_reply else "",
            enable_multicast=settings.enable_multicast,
            feiq_compat_ver=settings.feiq_compat_ver,
            # 群通道端口默认跟主端口一致（原版一个「自定义端口」管两边）。
            # 单机联调才需要分开：原版占着 2425 时，我们的主端口另取，
            # 但组播只发到 2425 —— 由调用方显式传入。
            group_port=getattr(settings, "group_port", None) or None,
            # ★ 1.9.63（§2.217）：指定网卡（原版「指定 IP 地址」）
            bind_ip=str(getattr(settings, "bind_ip", "") or ""),
        )
        self.service.signature = settings.signature
        self.service.absence = int(settings.absence)

        # ---- 传输 ----
        self.file_server = FileServer(port=self._port)
        self.file_server.set_rate_limit(settings.send_speed_limit)
        self.file_receiver = FileReceiver()
        self.file_receiver.resume_min_bytes = resume_min_bytes(settings)

        workers = max(1, min(16, int(settings.max_concurrent_transfers or 3)))
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="linx-dl")

        # ---- 状态 ----
        self._tasks: dict[str, TransferTask] = {}
        self._tasks_lock = threading.RLock()
        self._conversations: dict[str, Conversation] = {}
        self._known_contacts: dict[str, Peer] = {}
        #: 收到的**内嵌图片**消息，按 ``(peer_ip, packet_no)`` 索引。
        #: 图是自动接收的，下载完要把本地路径回填到这条消息上再广播一次，
        #: 否则界面永远只看到"有图但没地方显示"（§2.14）。
        self._image_msgs: dict[tuple[str, int], Message] = {}
        #: ``_image_dir()`` 降级到临时目录时记下最终路径，避免每次调用都刷一条相同的日志
        self._image_dir_logged: str = ""
        #: 上一次**成功发出**窗口抖动的时刻（按对端 IP）—— 原版 15 秒内只准抖一次，
        #: 多抖的那几次只在消息区留一行「您不能频繁地发送闪屏振动。」（§2.184）
        self._knock_at: dict[str, float] = {}
        #: ``_known_contacts`` 会被网络线程（_remember）与 UI 线程同时触碰
        self._contacts_lock = threading.RLock()
        self._conversations_lock = threading.RLock()
        self._running = False
        #: 回执超时扫描线程（对端不回应 = 发送失败，见 :meth:`_ack_loop`）
        self._ack_thread: Optional[threading.Thread] = None
        self._ack_stop = threading.Event()
        self._presence_thread: Optional[threading.Thread] = None
        #: 网段好友探测扫描器（1.10.15；随 start() 启动、stop() 停止）
        self._subnet_scanner: Optional[SubnetScanner] = None
        #: 对端共享目录的清单缓存 ``{ip: [条目]}``（§2.83）
        self._share_lists: dict[str, list] = {}
        #: ★ 1.8.41（§2.130）：内置 0x9A 凭证的轮换游标。四条真实密文各带一个
        #:   不同的 seq，永远重发同一条会被原版按 (MAC, gid, seq) 去重吞掉。
        self._share_credential_round = 0
        #: 我从共享列表里点了下载、正等对方发邀约的 ``{(ip, 文件名): 时间}``。
        #: ★ **只用来在日志里点一句"这是你刚点的那一项"**，不参与任何决定：
        #: 1.6.3 及以前这里会自动接收，用户明确反对（"不要自动开始下载，
        #: 要像对方发文件过来一样提示，我自己选接收 / 另存 / 拒收"）。
        self._share_pending: dict[tuple[str, str], float] = {}
        #: 已验证过共享密码的对端 ``{ip: 验证时间}``（§2.84）。
        #: 原版没有"会话"概念，验证过就一直算通过；这里给 10 分钟有效期，
        #: 免得一台机器验证一次之后整个进程生命周期都对它敞开。
        self._share_ok: dict[str, float] = {}
        #: 每个对端最近 600 秒内交过多少次共享密码 ``{ip: [时间...]}``（§2.84 ⑭）。
        #: ★ 反汇编查实的原版行为：收到 ``0x92`` 就 +1，**与这次对不对无关**，
        #: 600 秒内超过 10 次就回 ``Error:Password try too much!``。所以第 11 次
        #: 即使密码正确也会被挡 —— 这是原版自己的口径，1.6.9 及以前我们完全没实现。
        self._pwd_tries: dict[str, list[float]] = {}
        #: 我**最后发给**每个对端的那份清单 ``{ip: [条目]}``（§2.84）。
        #: ★ 对端报回来的序号是按"我上次发的那份"编的 —— 展开子目录之后也是
        #: 一样（子目录里那一份从 0 重新编号）。所以下载时必须按**这份**找回，
        #: 不能按共享根的当前内容找：那会把序号对上、名字对不上的**别的文件**
        #: 发出去，比"找不到"严重得多。
        self._served_lists: dict[str, list[dict]] = {}

        #: ★★ 1.9.3（§2.140）：我发给这个对端的**每一层**清单
        #: ``{ip: [(相对路径, [条目]), …]}``，最近的排最后（最多留 8 层）。
        #:
        #: 为什么不能只有 ``_served_lists`` 一个槽位：原版在子目录里点「下载」时
        #: 发的是 ``序号_HH:MM``，而同一时刻它可能还开着根清单（"下载整个共享
        #: 目录"），两层的序号都是 0、时间都是那个目录的 mtime —— 只留最后一层
        #: 就会把请求解到**另一层**去（轻则找不到，重则会发错文件）。
        #: 用户实测（§2.140）：子目录里点下载 ⇒ 序号 0 / 22:20 ⇒ 我们拿子目录那份
        #: 去对，第 0 项是 ``..``，被守卫拦下 ⇒ 原版一直等不到文件 ⇒ "没反应"。
        self._served_layers: dict[str, list[tuple[str, list[dict]]]] = {}

        #: ★★ 1.9.3（§2.141）：**还没决定收不收**的文件邀约 ``{(ip, 报文号): 邀约}``。
        #:
        #: 以前这份东西只存在于聊天窗右侧那块面板（``TransferPanel.offers``）里，
        #: 而聊天窗默认 ``release_resource_after_close=True``（关窗即 ``deleteLater``）
        #: ⇒ 关一次窗，待接收清单就没了，对端却还在等。用户实测："关闭聊天窗
        #: 再次打开后，待接收的文件就不显示了"。现在引擎持有它，窗口只是视图。
        self._pending_offers: dict[tuple[str, int], PendingOffer] = {}
        self._pending_lock = threading.Lock()

        #: 每个原版群最后用过的 ``seq``（``{wire_gid: seq}``），见 :meth:`_next_group_seq`。
        self._group_seq: dict[str, int] = {}
        #: ★ 1.8.6：``0xCC`` 学到的**全局**群水位下限（不带 gid）。
        #: 原版 seq = GetTickCount，虚机开机 3.5 小时就是 1257 万；本机刚重启
        #: 只有几百万 ⇒ 新群（本群水位还是 0）发的消息会被原版静默丢弃。
        self._group_seq_floor = 0
        #: ``ip -> MAC``：对端在群报文（封套第 3 段）或 ``0xC6`` 上报里
        #: 声明的 MAC。只放内存、不落库 —— 群窗口成员列表显示
        #: ``名字(MAC) (主机)`` 用，跟原版那两行对齐（§2.85）。
        self._group_macs: dict[str, str] = {}
        #: ★ 1.9.91（§2.254）：每个群**被踢出去的人**，记 MAC（主）与 IP（兜底）。
        #:   ``{wire_gid: {"mac": {MAC...}, "ip": {IP...}}}``。
        #:   没有它，被踢者还在每 5 秒发 ``0xC6``、再发条群消息，就被
        #:   ``_on_group_presence`` / ``_on_group_wire`` 无条件 ``add_members``
        #:   加回来 —— 用户实测「退群消息退了个寂寞」。
        #:   内存态：重启后清空，被踢者要回来得群主重新邀请（本来就是原版语义）。
        self._group_kicked: dict[str, dict[str, set[str]]] = {}
        #: ★ 1.9.92（§2.255）：**我已退出/被踢**的群（wire_gid）。
        #:   组播没法屏蔽，退群后还会收到这个 gid 的群消息；没有这份记录，
        #:   `_on_group_wire` 见 `group is None` 就 `attach_wire` 把群重建回来
        #:   （用户实测"退群了还能收到群消息"）。重新接受邀请时清掉。
        self._left_groups: set[str] = set()

        self._wire()

    # ------------------------------------------------------------------
    # 装配
    # ------------------------------------------------------------------

    def _wire(self) -> None:
        cb = self.callbacks

        self.service.on_peer_online = self._on_peer_online
        self.service.on_peer_offline = self._on_peer_offline
        self.service.on_peer_updated = self._on_peer_updated
        self.service.on_message = self._on_message
        self.service.on_message_read = self._on_message_read
        self.service.on_typing = lambda ip, t: cb.emit("typing", ip, t)
        self.service.on_open_chat = lambda ip, name: cb.emit("open_chat", ip, name)
        self.service.on_file_request = self._on_file_offer
        self.service.on_inline_image = self._on_inline_image
        self.service.on_inline_image_data = self._on_inline_image_data
        self.service.on_transfer_request = self._on_transfer_request
        self.service.on_log = self._to_ui_log

        # ---- 本版私有扩展（1.6.0，§2.82 / §2.83）----
        # 群消息 1.8.0 起只走原版通道（组播 0x400023），私有 0x7B 已删。
        self.service.on_group_wire = self._on_group_wire
        self.service.on_group_seq = self._note_group_seq
        self.service.on_group_floor = self._note_group_seq_floor
        self.service.on_group_invite = self._on_group_invite
        self.service.on_group_presence = self._on_group_presence
        self.service.on_group_member_leave = self._on_group_member_leave
        # ★ 1.8.7：群共享清单走同一条群通道（0x9A 请求 / 0xAC 清单，§2.93）。
        self.service.on_group_share_request = self._on_group_share_request
        self.service.on_group_share_list = self._on_group_share_list
        # ★ 1.8.16：解不开的原版 0x9A 也要盲答（§2.104）。
        self.service.on_group_share_ping = self._on_group_share_ping
        # ★ 1.8.26：有人点「下载」我们共享的条目（0x9C，§2.117）。
        self.service.on_group_share_download = self._on_group_share_download
        self.service.on_share_list_request = self._on_share_list_request
        # 私有通道的回清单（0x7F，带条目列表）—— 与下面原版 0x90 那个**不是同一个**
        self.service.on_share_list = self._on_share_list
        self.service.on_share_get = self._on_share_get

        # ---- 原版飞秋的「文件共享」（1.6.1，§2.84）----
        self.service.on_share_public = self._on_share_public
        self.service.on_orig_share_list = self._on_orig_share_list
        self.service.on_share_password = self._on_share_password
        self.service.on_share_answer = self._on_share_answer
        self.service.on_share_download = self._on_share_download
        # ★ 1.9.3（§2.142）：聊天窗那扇共享窗里点「下载」发的是 0x97（带文件名）
        self.service.on_share_get_file = self._on_share_get_file
        self.service.on_share_open_dir = self._on_share_open_dir
        self.service.on_share_list_error = self._on_share_list_error

        self.file_server.on_progress = lambda task: cb.emit(
            "transfer", self._reconcile_task(task)
        )
        self.file_server.on_done = self._on_send_done
        self.file_server.on_error = self._on_transfer_error
        self.file_server.on_log = self._to_ui_log

        self.file_receiver.on_progress = lambda task: cb.emit(
            "transfer", self._reconcile_task(task)
        )
        self.file_receiver.on_done = self._on_receive_done
        self.file_receiver.on_error = self._on_transfer_error
        self.file_receiver.on_log = self._to_ui_log

    def _to_ui_log(self, text: str) -> None:
        """网络层/传输层的日志转发：**只递界面**，文件那份它们自己已经写了。"""
        if self.callbacks.ui_log is not None:
            self.callbacks.emit("ui_log", text)
        else:
            self.callbacks.emit("log", text)

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def start(self) -> None:
        if self._running:
            return
        # 下载目录被兜底改过（重装系统后老路径失效，见 ``config._ensure_download_dir``）
        # 就明说一句 —— 否则用户只会看到"保存文件失败：拒绝访问"，想不到是设置项。
        reset_from = getattr(self.settings, "_download_dir_reset_from", "")
        if reset_from:
            self.callbacks.emit(
                "log",
                f"下载目录 {reset_from} 不可用，本次改用 {self.settings.download_dir}",
            )
        # §2.147：旧默认目录（``~/Downloads/飞秋接收文件``）按新规则挪到数据目录。
        # 这不是"不可用"，是"按新规则换了位置"，文案必须分开 —— 否则用户会以为
        # 自己原来的目录坏了。
        moved_from = getattr(self.settings, "_download_dir_moved_from", "")
        if moved_from:
            self.callbacks.emit(
                "log",
                f"接收目录 {moved_from} 已迁到 {self.settings.download_dir}"
                f"（收到的东西统一放程序目录下）",
            )
        # 恢复已知联系人（含离线），供"对方离线也可发消息"使用
        for peer in self.history.load_peers():
            with self._contacts_lock:
                self._known_contacts[peer.ip] = peer

        for target in self.settings.extra_targets:
            self.service.transport.add_target(target)

        # 两个服务共用一个端口号（IPMSG 惯例）。必须**成对**启动：
        # 若 file_server 起来了而 service 失败（典型场景就是端口被别的
        # 客户端占着），这里的回滚能避免 TCP 监听泄漏 —— 否则 stop()
        # 会因为 _running 仍是 False 而提前返回，socket 就没人关了。
        try:
            self.file_server.start()
            self.service.start()
        except OSError:
            self.file_server.stop()
            try:
                self.service.stop()
            except Exception:  # noqa: BLE001
                log.exception("回滚协议服务失败")
            raise
        self._running = True
        self._ack_stop.clear()
        self._ack_thread = threading.Thread(
            target=self._ack_loop, name="linx-ack-sweep", daemon=True
        )
        self._ack_thread.start()
        # 群成员身份上报：让原版群窗口能看见我们（§2.90 ⑪）。
        # 与 ACK 扫描共用停止信号，stop() 一次就能把两个线程都收掉。
        self._presence_thread = threading.Thread(
            target=self._presence_loop, name="linx-group-presence", daemon=True
        )
        self._presence_thread.start()
        # ★ 1.10.15：「网段好友IP设置」—— 其他网段的地址走**单播探测**（按范围
        #   展开、可分批），不再把整条范围串塞进广播目标列表。
        if self._subnet_scanner is None:
            self._subnet_scanner = SubnetScanner(
                probe=self._probe_subnet,
                get_config=self._subnet_scan_config,
                log=self._log_subnet,
            )
        self._subnet_scanner.start()
        self._subnet_scanner.trigger()
        self.callbacks.emit("log", f"引擎已启动（端口 {self._port}）")

    def _presence_loop(self) -> None:
        """周期广播"我在这些群里"，直到 stop()。"""
        while not self._ack_stop.wait(GROUP_PRESENCE_INTERVAL):
            try:
                self.announce_group_presence()
            except Exception:  # noqa: BLE001
                log.exception("群成员身份上报失败")

    def _ack_loop(self) -> None:
        """定期把"超时没等到回执"的消息判为发送失败。

        UDP 的 ``sendto`` 成功**不代表**对方收到。对端悄悄掉线
        （拔网线 / 断电 / 被防火墙拦，没发 ``BR_EXIT``）时，消息会一直停在
        "已发送"。原版飞秋遇到这种情况会显示发送失败，这里做同样的兜底。
        """
        while not self._ack_stop.wait(ACK_SWEEP_INTERVAL):
            try:
                expired = self.service.sweep_ack_timeouts()
            except Exception:  # noqa: BLE001
                log.exception("回执超时扫描失败")
                continue
            for msg in expired:
                self._on_message(msg)

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        if self._subnet_scanner is not None:
            self._subnet_scanner.stop()
        self._ack_stop.set()
        self._ack_thread = None
        self._presence_thread = None
        try:
            self.service.stop()
        except Exception:  # noqa: BLE001
            log.exception("停止协议服务失败")
        try:
            self.file_server.stop()
        except Exception:  # noqa: BLE001
            log.exception("停止文件服务失败")
        self._pool.shutdown(wait=False, cancel_futures=True)
        self.history.flush()
        self.callbacks.emit("log", "引擎已停止")

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def port(self) -> int:
        return self._port

    # ------------------------------------------------------------------
    # 状态维护（透传给协议服务）
    # ------------------------------------------------------------------

    def refresh(self, clear: bool = False) -> None:
        """刷新在线列表（飞秋的"刷新"/"清空用户列表刷新"）。"""
        self.service.refresh(clear=clear)
        self.reload_subnets()

    def heartbeat(self) -> None:
        """在线状态跟踪的心跳：静默重广播一次上线（§2.28）。

        与 :meth:`refresh` 的区别只是**不写 UI 日志** —— 每分钟一次的
        "广播上线"会把日志面板刷满。对端的 ``ANSENTRY`` 回来后，
        :class:`~linx.core.discovery.PresenceTracker` 就能把对方的
        ``last_seen`` 续上，安安静静挂着的原版不会再被误判离线。
        """
        self.service.entry(quiet=True)
        # 心跳也是"刷新"的一种：顺带把其他网段的地址探测一遍
        self.reload_subnets()

    def set_absence(self, absence: int, signature: Optional[str] = None) -> None:
        """切换用户状态，并持久化。

        ``signature`` 为 ``None`` = 不动签名；空串 = 明确清空签名。
        判 ``is not None`` 而不是真值，否则永远清不掉签名（空串会被当成"没传"）。
        """
        if absence not in ABSENCE_STATES:
            absence = 0
        if signature is None:
            signature = self.settings.signature
        self.service.set_absence(absence, signature)
        self.settings.absence = absence
        if signature is not None:
            self.settings.signature = signature

    def add_subnet(self, address: str) -> str:
        """增加其他网段好友（单个 IP 或 ``起-止`` 范围）。返回规范化后的写法。

        非法输入抛 ``ValueError``（界面自己先校验，这里是最后一道闸）。
        """
        parsed = parse_range(address)
        if parsed is None:
            raise ValueError(f"不是合法的 IP 或 IP 范围：{address!r}")
        text = format_range(*parsed)
        if text not in self.settings.extra_subnets:
            self.settings.extra_subnets.append(text)
        self.reload_subnets()
        return text

    def remove_subnet(self, address: str) -> bool:
        """移除一个网段条目；返回是否真的移除了。"""
        parsed = parse_range(address)
        text = format_range(*parsed) if parsed is not None else (address or "").strip()
        try:
            self.settings.extra_subnets.remove(text)
        except ValueError:
            return False
        self.reload_subnets()
        return True

    # ---- 网段探测（1.10.15）------------------------------------------

    def _subnet_scan_config(self) -> SubnetScanConfig:
        s = self.settings
        return SubnetScanConfig(
            ranges=list(getattr(s, "extra_subnets", None) or []),
            ip_list=list(getattr(s, "subnet_ip_list", None) or []),
            use_ip_list=bool(getattr(s, "subnet_ip_list_enabled", False)),
            batch_enabled=bool(getattr(s, "subnet_batch_enabled", False)),
            batch_size=int(getattr(s, "subnet_batch_size", 255) or 255),
            batch_interval=float(getattr(s, "subnet_batch_interval", 3.0) or 0.0),
        )

    def _probe_subnet(self, host: str, port: Optional[int]) -> bool:
        if not self._running:
            return False
        return self.service.probe_host(host, port)

    def _log_subnet(self, text: str) -> None:
        self.callbacks.emit("log", text)

    def reload_subnets(self) -> None:
        """网段好友配置变了（或到刷新时刻）：尽快跑一轮探测。"""
        scanner = self._subnet_scanner
        if scanner is not None and self._running:
            scanner.trigger()

    def subnet_stats(self) -> dict:
        """当前扫描器的统计（诊断/自动化测试用）。"""
        scanner = self._subnet_scanner
        if scanner is None:
            return {"cycles": 0, "sent": 0, "targets": 0, "batches": 0, "truncated": False}
        return scanner.stats()

    def send_to_tray_notice(self, text: str) -> None:
        """把一条系统提示写进引擎日志（UI 可显示在状态栏）。"""
        self.callbacks.emit("log", text)

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def online_peers(self) -> list[Peer]:
        """当前在线的对端。"""
        return self.service.online_peers()

    def known_contacts(self) -> list[Peer]:
        """历史联系人（含离线）。在线时以在线信息为准。"""
        with self._contacts_lock:
            out: dict[str, Peer] = dict(self._known_contacts)
        out.update({p.ip: p for p in self.service.online_peers()})
        return list(out.values())

    def get_peer(self, ip: str) -> Optional[Peer]:
        """取对端信息：优先在线表，其次历史联系人。"""
        peer = self.service.peers.get(ip)
        if peer is not None:
            return peer
        with self._contacts_lock:
            return self._known_contacts.get(ip)

    def is_online(self, ip: str) -> bool:
        return ip in self.service.peers

    def forget_contact(self, ip: str) -> None:
        """把一个对端从在线表与历史联系人里移除（聊天记录保留）。"""
        with self._contacts_lock:
            self._known_contacts.pop(ip, None)
        self.service.peers.pop(ip, None)
        try:
            self.history.delete_peer(ip)
        except Exception:  # noqa: BLE001
            log.exception("删除联系人失败")

    def forget_offline_contacts(self) -> int:
        """移除所有当前离线的历史联系人，返回移除数量。"""
        online = set(self.service.peers)
        with self._contacts_lock:
            stale = [ip for ip in list(self._known_contacts) if ip not in online]
        for ip in stale:
            self.forget_contact(ip)
        return len(stale)

    def conversation(self, peer_ip: str) -> Conversation:
        """取（或建）一个会话对象。"""
        with self._conversations_lock:
            conv = self._conversations.get(peer_ip)
        if conv is not None:
            return conv

        conv = Conversation(peer_ip=peer_ip)
        conv.messages = self.history.recent_messages(peer_ip, limit=500)
        # 历史里读出来的图片消息不带本地路径（数据库只存 file_id/名/大小）。
        # 收下的图就躺在下载目录里，按名字找回来，这样**重开程序**后
        # 聊天记录里的老图照样显示，而不是变成一条空消息。
        for msg in conv.messages:
            if msg.kind == MessageKind.IMAGE:
                self._backfill_image_path(msg)
        if conv.messages:
            conv.last_active = conv.messages[-1].timestamp
        with self._conversations_lock:
            # 另一个线程可能刚好也建好了，用先到的那个
            return self._conversations.setdefault(peer_ip, conv)

    def _backfill_image_path(self, msg: Message) -> None:
        """给历史里的图片消息补上本地路径。

        三级兜底，顺序有讲究（§2.71）：

        1. 附件自己带 ``local_path``（1.5.10 起才存）；
        2. 按**文件名**在下载目录 / 图片目录里找，含**同名不同后缀**
           —— 截图落盘是 PNG、发出去时转成 JPEG，名字对不上；
        3. 查**传输表** ``(peer_ip, name) → local_path`` —— 收到的图落盘时被改名成
           ``linx-<传输号>-<哈希>.jpg``，只按消息名在目录里翻是永远翻不到的，
           传输表里两个名字都在，只能靠它牵线。
        """
        for att in msg.attachments:
            if att.local_path and os.path.exists(att.local_path):
                continue
            hit = self._find_image_on_disk(att)
            if not hit:
                hit = self.history.transfer_local_path(msg.peer_ip, att.name)
                if hit and not os.path.exists(hit):
                    hit = ""
            if hit:
                att.local_path = hit

    def _find_image_on_disk(self, att: Attachment) -> str:
        """按文件名（含换后缀）在图片相关目录里找，找到返回路径。"""
        stem = os.path.splitext(att.name)[0]
        for folder in (self.settings.download_dir, self._image_dir()):
            candidate = os.path.join(folder, att.name)
            if os.path.exists(candidate):
                return candidate
            for ext in (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp"):
                other = os.path.join(folder, stem + ext)
                if os.path.exists(other):
                    return other
        return ""

    def _image_dir(self) -> str:
        """截图/收图的落盘目录（与下载目录分开，避免混在一起）。

        ★ 1.9.6（§2.146）：**不再是简单拼 ``<下载目录>/images``**，走
        :func:`linx.store.config.image_write_dir` —— 配置里的下载目录可能
        "存在但写不进去"（重装系统前的旧用户桌面），那种目录拼出来的路径
        会让图片收全了却落不了盘、界面一片空白。写不进去时它会退到临时目录，
        返回值变了但**图能显示**，这是用户唯一在意的结果。
        """
        folder = image_write_dir(self.settings.download_dir)
        if folder != os.path.join(self.settings.download_dir, "images"):
            # 只在真正降级时说一次（``image_write_dir`` 内部有缓存，这里会被
            # 反复调用；重复刷同一句日志等于噪音）
            if folder != self._image_dir_logged:
                self._image_dir_logged = folder
                self.callbacks.emit(
                    "log",
                    f"图片目录 {os.path.join(self.settings.download_dir, 'images')} "
                    f"不可写，接收的图片改存 {folder}（可在设置里改下载目录）",
                )
        return folder

    def history_messages(
        self, peer_ip: str, limit: int = 500, since: float = 0.0
    ) -> list[Message]:
        """读历史消息。**图片消息要顺手回填本地路径**（§2.71）。

        聊天窗的重开走的是这条路径（``ChatWindow.load_history``），不经过
        ``_get_conversation``；以前只在会话首次构建时回填，于是关掉聊天窗
        再打开，图就又没了。

        :param since: 只要 ``ts > since`` 的（「消空内容」的时间游标，§2.73）。
        """
        messages = self.history.recent_messages(peer_ip, limit=limit, since=since)
        for msg in messages:
            if msg.kind == MessageKind.IMAGE:
                self._backfill_image_path(msg)
        return messages

    def search_messages(self, keyword: str, peer_ip: Optional[str] = None):
        return self.history.search_messages(keyword, peer_ip)

    def active_transfers(self) -> list[TransferTask]:
        with self._tasks_lock:
            return [
                t
                for t in self._tasks.values()
                if t.state in (TransferState.PENDING, TransferState.ACTIVE)
            ]

    def all_transfers(self) -> list[TransferTask]:
        with self._tasks_lock:
            return list(self._tasks.values())

    # ------------------------------------------------------------------
    # 出站：消息
    # ------------------------------------------------------------------

    def _resolve_peer(self, peer_ip: str, name: str = "", host: str = "") -> Peer:
        """把一个 IP 变成可用于发送的 Peer（必要时造一个占位对象）。"""
        peer = self.service.peers.get(peer_ip)
        if peer is None:
            with self._contacts_lock:
                peer = self._known_contacts.get(peer_ip)
        if peer is None:
            peer = Peer(ip=peer_ip, name=name, host=host)
            with self._contacts_lock:
                self._known_contacts[peer_ip] = peer
        return peer

    def _offline_message(
        self,
        peer: Peer,
        text: str,
        *,
        kind: MessageKind = MessageKind.TEXT,
        attachments: Optional[list[Attachment]] = None,
    ) -> Message:
        """对端离线时直接构造一条"发送失败"消息（不经过网络）。

        与飞秋行为一致：飞秋的列表里离线用户根本不显示，也没有"离线暂存、
        上线后补发"这回事。这里同样直接判失败，让用户立刻在气泡上看到结果，
        而不是让消息悄悄躺在队列里、永远发不出去。
        """
        msg = Message(
            peer_ip=peer.ip,
            text=text,
            direction=Direction.OUT,
            kind=kind,
            state=MessageState.FAILED,
            peer_name=peer.name,
            peer_host=peer.host,
            error="对方已离线",
            attachments=list(attachments or []),
        )
        self._record_outgoing(msg)
        self.callbacks.emit("log", f"{peer.display_name} 已离线，消息未发送")
        return msg

    def send_text(
        self, peer_ip: str, text: str, *, need_ack: bool = True,
        multicast: bool = False,
    ) -> Message:
        """发送纯文本消息。

        对端离线时**直接判为发送失败**，不排队等待补发（见 :meth:`_offline_message`）。

        :param multicast: 「多人发送」标记（§2.144）。原版「与多人对话」窗群发
            时置 ``MULTICASTOPT``，对方消息头后面就会多一个 `` (多人发送)``。
        """
        # ★ 1.9.37（§2.187）：发给自己 = 本地回显（原样落库，不发报文）
        if self.is_self(peer_ip):
            return self._self_echo(peer_ip, text=text)
        peer = self._resolve_peer(peer_ip)
        if not self.is_online(peer_ip):
            return self._offline_message(peer, text)
        msg = self.service.send_text(
            peer, text, need_ack=need_ack, multicast=multicast
        )
        self._record_outgoing(msg)
        return msg

    def send_knock(self, peer_ip: str) -> Optional[Message]:
        """发送窗口抖动。

        ★ 1.9.37（§2.184）：**同一个对端 15 秒内只准抖一次**，多抖的那几次
        只留一行提示、报文一条都不发 —— 原版就是这个规矩：

            您给对方发送了一个闪屏振动。
            您不能频繁地发送闪屏振动。
            您不能频繁地发送闪屏振动。

        返回 ``None`` 表示"被限流，什么都没发"（调用方据此在消息区补那句
        提示），返回 ``Message`` 才是真发出去了。
        """
        now = time.time()
        last = self._knock_at.get(peer_ip)
        if last is not None and now - last < KNOCK_MIN_INTERVAL:
            log.info(
                "抖动被限流：%s 距上次只有 %.1f 秒（下限 %.0f 秒）",
                peer_ip, now - last, KNOCK_MIN_INTERVAL,
            )
            return None
        # ★ 1.9.37（§2.187）：抖自己 = 本地留一行提示（不发报文、也不抖窗）
        if self.is_self(peer_ip):
            self._knock_at[peer_ip] = now
            return self._self_echo(peer_ip, kind=MessageKind.KNOCK)
        peer = self._resolve_peer(peer_ip)
        msg = self.service.send_knock(peer)
        self._knock_at[peer_ip] = now
        self._record_outgoing(msg, kind=MessageKind.KNOCK)
        return msg

    def send_typing(self, peer_ip: str, typing: bool) -> None:
        """通知对方"我正在输入"。"""
        peer = self.service.peers.get(peer_ip)
        if peer is not None and self.settings.show_input_state:
            self.service.send_typing(peer, typing)

    # ------------------------------------------------------------------
    # 群聊（§2.82）
    # ------------------------------------------------------------------

    def groups(self) -> list[dict]:
        """本地群表（**同一份内存对象**，且首次访问时规范化并回写 settings）。

        ★ 为什么不是每次 ``normalize(settings.chat_groups)``：``normalize`` 会
        造新的 dict，于是调用方手里那份引用立刻失效 —— 界面拿到的群改完名字，
        存回 ``settings`` 的是另一批对象，``find`` 又找不到原来那个。
        这里只在首次访问时规范化一次，之后所有人共用同一批 dict；
        要用 JSON 落盘时再复制（``GroupChatWindow._persist`` 就是这么做的）。
        """
        registry = getattr(self, "_groups", None)
        if registry is None:
            registry = groups_mod.normalize(self.settings.chat_groups)
            self._groups = registry
            self.settings.chat_groups = registry
        return registry

    def send_group_message(self, group_id: str, text: str) -> tuple[int, list[str]]:
        """把一条消息发到群里（原版通道：UDP 组播 + Blowfish，§2.89）。

        :return: ``(1, [])`` 表示"已发出"；``(0, [])`` 表示没发出去（组不存在／
                 空正文／组播通道不可用）。第二个元素保留给界面，但组播通道
                 没有"谁在线"的概念 —— 原版也一样，发出去就算成功。

        ★ 1.8.0 起**不再按成员逐个单播**：原版根本不认那个私有报文，
        而且逐个单播会把群内容发给同一网段里不是成员的人（§2.82 的老妥协）。
        """
        group = groups_mod.find(self.groups(), group_id)
        if group is None or not (text or "").strip():
            return 0, []

        wire_gid = (group.get("wire_gid") or "").strip().lower()
        if not wire_gid:
            # 本版自己新建的群没有原版群标识，没有组播通道可发。
            self.send_to_tray_notice(
                f"群「{group.get('name','')}」没有原版群标识（wire_gid），"
                "不能发到组播通道"
            )
            return 0, []

        seq = self._next_group_seq(wire_gid)
        ok = self.service.send_group_datagram(wire_gid, seq, text)
        if not ok:
            return 0, []

        msg = Message(
            peer_ip=groups_mod.group_session_id(group_id),
            peer_name=group["name"],
            text=text,
            # ★ 1.9.73（§2.227）：自己发的群消息也要有 ``名字(MAC`` 头 ——
            #   原版对收发用同一套头，只是自己那条没有「对话」链接。
            note=groups_mod.group_wire_sender(
                "", self.settings.display_name, primary_mac(), ""
            ),
            direction=Direction.OUT,
            kind=MessageKind.TEXT,
            state=MessageState.SENT,
            timestamp=groups_mod.now(),
        )
        self._on_message(msg)
        return 1, []

    def send_group_image(self, group_id: str, path: str) -> tuple[int, list[str]]:
        """往群里发一张**内嵌图片**（截图），走原版群图通道（§2.157）。

        与单聊 :meth:`send_image` 的区别是形状，不是"发没发"：

        ==========================  ==========================================
        单聊                          群聊
        ==========================  ==========================================
        ``SENDMSG`` 占位 + ``0xC0``   ``0x400023`` 组播占位 + ``0xC0`` 分块
        ==========================  ==========================================

        ★ 1.9.16 群聊直接调 ``send_image`` **逐人发单聊图**：原版群窗没有
        槽位 ⇒ 什么都看不到，只在单聊窗收到一张图（用户原话「发群里原版
        看不到，同时还收到了单聊信息」）。群通道只支持文字，但**图片占位
        标记本身就是一段文字**，图数据仍走 ``0xC0`` 单播 —— 这正是原版
        自己在群里发截图时的做法。

        ★ 1.9.20（§2.160）载荷换成原版原生 ``LZW!`` 压缩 DIB：v165 真机
        byte diff 显示原版自己发群图是 ``LZW!``（43573 字节 / 183×231），
        我们发 JPEG（5007 字节），原版群窗只画一枚绿色小图片图标。
        **只换载荷字节，报文形状一字不改**（v165 两段式已验证不打崩对端）；
        单聊 ``send_image`` 仍用 JPEG（§2.25 真机验证过能画出来）。
        压完过不了 :func:`lzw_image.verify` 就如实报错、不发。

        :return: ``(发出的图片张数, 送达的 IP 列表)``；``0`` 表示没发出去。
        """
        group = groups_mod.find(self.groups(), group_id)
        if group is None or not os.path.isfile(path):
            return 0, []
        wire_gid = (group.get("wire_gid") or "").strip().lower()
        if not wire_gid:
            self.send_to_tray_notice(
                f"群「{group.get('name', '')}」没有原版群标识（wire_gid），"
                "图片发不出去"
            )
            return 0, []
        # ★ 不按 is_online 过滤：群通道是组播、UDP 无连接，成员表里的 IP
        #   就是唯一可发的地址。v162 用 is_online 卡过一道，日志里于是出现
        #   「截图已发给 1 人（1 人离线）」而实际对端明明在线 —— 在线判定
        #   只看最近有没有报文，不能拿来当"能不能发"的闸门。
        members = [ip for ip in (group.get("members") or []) if ip]
        if not members:
            return 0, []

        # ★ 群图走原版原生 LZW! DIB，不是单聊那套 JPEG。encode_lzw 内部
        #   已用本仓解码器 verify() 复核过码流，过不了就返 None。
        #
        # ★ 1.9.29（§2.169）：编码是**同步**跑的（纯 Python LZW，1080p 约 2 秒），
        #   点完发送到出图之间界面会停一下。先打一条日志，别让用户以为没反应
        #   （打包版没有控制台，这条只进 linx.log，但至少事后能对上时间）。
        from .imaging import (  # 惰性导入 Qt
            GROUP_MAX_CHUNKS, GROUP_MAX_SIDE, encode_jpeg, jpeg_name_for,
        )
        self.callbacks.emit(
            "log", f"正在把 {os.path.basename(path)} 转成群图（原版 LZW）…"
        )
        # ★ 1.9.42（§2.193）：**必须显式传群图的块数上限**。以前这里用默认值，
        #   而默认是单聊的 ``MAX_INLINE_CHUNKS``（500）—— 群图实际一直在按 500
        #   块放行，比验证过的 400 多出 25%，日志里却印着"上限 500"（和文档
        #   里的 400 对不上，正是这个参数没传）。
        # ★ 1.9.49（§2.202）：上限提到 2800（原 400 把真实截图压成 400 像素）。
        #   `LINX_GRPIMG_MAX_CHUNKS` 可在真机上临时调小，不必重新打包。
        limit = int(
            os.environ.get("LINX_GRPIMG_MAX_CHUNKS") or GROUP_MAX_CHUNKS
        )
        blob = encode_jpeg(
            path, max_chunks=max(1, limit), max_side=GROUP_MAX_SIDE
        )
        if not blob:
            # ★ 1.9.30（§2.171）：encode_lzw 现在会因为"压到最小仍超过对端
            #   能收的块数"而返回 None（以前是"照发"）。群图超限发出去会把
            #   原版打闪退，所以这里必须**明确告诉用户**，不能只写日志
            #   （打包版没有控制台，状态栏又只闪 6 秒）。
            self.callbacks.emit(
                "log", f"群图片转不成原版 LZW 图或超出可发送大小：{path}"
            )
            self.send_to_tray_notice(
                f"群图片没能发出去：{os.path.basename(path)} 压缩后仍超过对端"
                "可以接收的分块数（原版收到过大的群图会闪退）。"
                "请先裁剪或压缩这张图再发。"
            )
            return 0, []

        seq = self._next_group_seq(wire_gid)
        group_ok, reached = self.service.send_group_image(
            wire_gid, seq, new_transfer_id(), blob, members
        )
        if not group_ok:
            return 0, []
        # 自己发的那条也要落进**群会话**：以前群窗点完发送一片空白，
        # 只有一行状态文字，用户根本不知道自己发过什么。
        msg = Message(
            peer_ip=groups_mod.group_session_id(group_id),
            peer_name=group["name"],
            text="",
            direction=Direction.OUT,
            kind=MessageKind.IMAGE,
            state=MessageState.SENT,
            timestamp=groups_mod.now(),
            attachments=[Attachment(
                file_id=0,
                name=jpeg_name_for(path),
                size=len(blob),
                local_path=os.path.abspath(path),
            )],
        )
        self._on_message(msg)
        self.callbacks.emit(
            "log",
            f"群图片已发：{os.path.basename(path)} → 发往 {len(reached)} 个成员",
        )
        return 1, reached

    def invite_to_group(self, group_id: str, ips) -> tuple[int, list[str]]:
        """邀请若干人加入某个群（原版 ``0xC5`` / ``0xC9``，§2.90）。

        :return: ``(发出去的条数, 失败的 IP 列表)``。

        ★ 邀请**必须由群主身份发出**：载荷里写的群主 MAC 和报文 Ver 段里的
        发送方 MAC 必须一致，否则被邀请者的原版会当成"冒充群主"直接丢弃 ——
        这正是 §2.88 那五次伪造实验全部失败的原因（当时让 ``PC`` 发
        一条"群主是 ``haha``"的邀请）。所以这里两者都取本机群身份。

        ★ 本版建群后**自己就是群主**，所以这条路径天然自洽。

        ★ **必须发三条**（2026-11-06 双原版实测）：先 ``C5`` 建群、紧接着
        ``C9`` 补群资料，最后 ``C6``（198）上报"我在这个群里"。

        ⚠ 之前只发前两条，原版群窗口一律 `成员列表(1/1)`。曾误判成
        "成员是拉的、得反 `0xCE` 回复格式"，**那个结论是错的**（§2.90 ⑨）。
        真相是 ``C9`` 只是群资料广播，**``C6`` 才是成员身份上报**；补上第 3 条
        对端立刻显示两个人。``0xCD`` 只是刷新时的一次询问，答案早就在周期
        性的 ``C6`` 里了。
        """
        group = groups_mod.find(self.groups(), group_id)
        if group is None:
            return 0, []
        wire_gid = (group.get("wire_gid") or "").strip().lower()
        if not wire_gid:
            self.send_to_tray_notice(
                f"群「{group.get('name', '')}」没有群标识，邀请发不出去"
            )
            return 0, []

        seq = self._next_group_seq(wire_gid)
        # 成员表要填**对端认得的真 MAC**：群身份串首字节置了本地管理位
        # （见 transport.group_identity_mac），和原版好友列表里的 MAC 对不上，
        # 填进去只会显示成"未知用户"。
        member_macs = [primary_mac()]
        done = 0
        failed: list[str] = []
        for ip in ips:
            ip = (ip or "").strip()
            if not ip:
                continue
            ok = self.service.send_group_invite(
                ip, wire_gid, seq, group.get("name", "")
            )
            if ok:
                # 建群那条已经发出去了，紧跟一条带成员表的 C9。
                # 失败不算邀请失败 —— 群已经建起来了，只是对方看到 1 个人。
                #
                # ★★ 1.8.22：``C9`` 必须**另取一个 seq**。原版自己发这一对时
                #   就是两条不同的号（实测 ``57727121`` / ``57727163``）——
                #   相差 42，正好是两次组包之间的毫秒数。原版对群报文按
                #   ``(发送方, gid, seq)`` 去重（§2.89），沿用同一个 seq 的话
                #   第二条 C9 会被当成"C5 的重发"直接丢掉，对方就只拿到一个
                #   没成员表的群。
                full_seq = self._next_group_seq(wire_gid)
                if not self.service.send_group_invite(
                    ip, wire_gid, full_seq, group.get("name", ""),
                    full=True, members=member_macs,
                ):
                    self.callbacks.emit(
                        "log", f"群成员表没发给 {ip}（群已建好，对方只看到自己）"
                    )
                # ★ 第 3 条：``C6`` 成员身份上报。seq 必须**另取一个** ——
                #   服务层对邀请/上报共用 ``(gid, seq)`` 去重表，沿用 seq 会被
                #   当成重发直接丢掉，界面就还是 1/1。
                pseq = self._next_group_seq(wire_gid)
                if not self.service.send_group_presence(wire_gid, pseq, ip):
                    self.callbacks.emit(
                        "log", f"群成员身份没上报给 {ip}（对方可能只看到自己）"
                    )
                done += 1
            else:
                failed.append(ip)
        if done:
            self.callbacks.emit(
                "log", f"已向 {done} 人发出加入群「{group.get('name', '')}」的邀请"
            )
        return done, failed

    def announce_group_presence(self) -> int:
        """对所有**已知群**广播一次 ``C6`` 成员身份上报（§2.90 ⑪）。

        原版每 5 秒一轮，对端就靠它累积成员表；我们照做。既点对点发给已记录的
        成员，也往组播发一份（跨网段 / 还没记住对端 IP 时靠它兜住）。

        :return: 成功发出上报的群数。
        """
        count = 0
        for group in self.groups():
            wire = (group.get("wire_gid") or "").strip().lower()
            if len(wire) != 8:
                continue
            seq = self._next_group_seq(wire)
            ok = False
            for raw_ip in group.get("members") or []:
                ip = str(raw_ip or "").strip()
                if ip:
                    ok = self.service.send_group_presence(wire, seq, ip) or ok
            ok = self.service.send_group_presence(
                wire, seq, multicast=True
            ) or ok
            if ok:
                count += 1
        return count

    def _on_group_presence(
        self, wire_gid: str, seq: int, ip: str, mac: str
    ) -> None:
        """别人上报"我在群 X 里" —— 把他记进该群的成员表（§2.90 ⑪）。

        ★ **不自动建群**：陌生群标识可能只是路过的一台机器在广播它自己的群，
          凭一条上报就往用户群表里塞条目太吵。只有我们已经加入的群才更新。
        """
        self._note_group_seq(wire_gid, seq)
        if str(mac or "").strip():
            self._group_macs[ip] = str(mac).upper()
        # ★ 1.9.92：已退/被踢的群，别人的 C6 也不该把它重建回来。
        if (wire_gid or "").strip().lower() in self._left_groups:
            return
        # ★ 1.9.91：被踢出的人还每 5 秒发 C6 心跳 —— 不许他靠心跳回加。
        if self._is_kicked(wire_gid, ip, mac):
            return
        registry = self.groups()
        group = groups_mod.find_by_wire(registry, wire_gid)
        if group is None:
            return
        if groups_mod.add_members(group, [ip]):
            self.settings.chat_groups = registry
            self.callbacks.emit("groups_changed", group)

    def group_mac(self, ip: str) -> str:
        """对端在群里声明过的 MAC；没收到过给空串。"""
        return self._group_macs.get(ip or "", "")

    # ------------------------------------------------------------------
    # 群共享清单（1.8.7，§2.93）
    #
    # 原版打开「群共享文件」窗时发 0x9A 请求（明文只有 QUNMSGMARK 头），
    # 改共享条目时发 0xAC；都走群消息那条组播通道。这里实现请求 → 应答 →
    # 按群号归并，界面 GroupShareDialog 直接读聚合结果。
    # ------------------------------------------------------------------

    @staticmethod
    def share_from_text(display: str, host: str, ip: str, nick: str) -> str:
        """共享窗「来自于」列的原版形状：``显示名(主机名)IP(昵称)``。

        ★ 1.8.29（§2.117）：跨进程读原版那次表得到的**原始值**是

        * ``PC(PC-DEV2)172.24.16.1(PC)``
        * ``虚拟w10(PC-PEER)172.24.28.89(haha)``

        四段依次是 **显示名 / 主机名 / IP / 报文头昵称**。我们以前只填显示名，
        列里就一个 ``PC``，和原版差三截。

        注：原版第一段其实是**群名片**（没设群名片就等于昵称），本版没有群名片
        概念，用显示名顶 —— 对没设名片的人（绝大多数）结果完全一致。

        ★ 1.8.43：**群共享窗和「文件共享」窗共用这一个函数**（2026-11-16 原版
        文件共享窗截图里同样是 ``PC(DESKTOP-ROJ4E9T)192.168.240.1(PC)``）。
        以前 ``ShareWindow`` 只写 ``display_name``（本机还多个「（本机）」），
        和原版差三截。
        """
        name = (display or nick or "").strip()
        text = name
        host = (host or "").strip()
        if host:
            text += f"({host})"
        text += (ip or "").strip()
        nick = (nick or "").strip()
        if nick:
            text += f"({nick})"
        return text

    #: 旧名（1.8.29~1.8.42 内部调用）；对外统一用 :meth:`share_from_text`。
    _share_from_text = share_from_text

    def _group_share_local(self, group: dict) -> list[dict]:
        """本机在这个群里共享的条目（带 ``from``，让对端知道是谁共享的）。"""
        out: list[dict] = []
        for entry in list(group.get("share_entries") or []):
            if not isinstance(entry, dict):
                continue
            item = dict(entry)
            # ★ 1.8.29：四段形状 ``显示名(主机名)IP(昵称)``，与原版逐字对齐
            #   （原来是裸显示名，列里只有一个 PC）。
            item["from"] = self._share_from_text(
                str(getattr(self.settings, "display_name", "") or ""),
                str(getattr(self.service, "host_name", "") or ""),
                str(getattr(self.service, "share_ip", "") or ""),
                str(getattr(self.settings, "user_name", "") or ""),
            )
            out.append(item)
        return out

    def self_ip(self) -> str:
        """本机对外用的地址（"和自己对话"的**会话 key** 就用它）。

        ★ 1.9.61（§2.215）：以前这个选择散在两个地方 —— `multi_chat._ip_rank`
        和 `main_window.self_peer()`，挑出来的 IP 可能不同。发给自己时消息落在
        A 会话、而"自己"聊天窗监听 B ⇒ 用户看到"**没收到**"。
        现在统一走这里（排序规则见模块级 :func:`ip_rank`）。
        """
        ips = [
            ip for ip in (getattr(self.service, "_local_ips", None) or ()) if ip
        ]
        # ★ 1.9.63（§2.217）：设置里钉死了网卡就用它（原版「指定 IP 地址」）
        want = str(getattr(self.settings, "bind_ip", "") or "").strip()
        if want and (not ips or want in ips):
            return want
        if not ips:
            return "127.0.0.1"
        return min(ips, key=ip_rank)

    def is_self(self, peer_ip: str) -> bool:
        """这个 IP 是不是**本机自己**（§2.187：「和自己对话」的分流依据）。

        用户 2026-11-23：``主界面双击自己应该打开普通对话框允许自己和自己对话
        发图片或者文件，抖动等``。本机 IP 不在 ``peers`` 里，所以"发给自己"
        只能走本地回显（:meth:`_self_echo`），不能真的往网络上打 —— 打出去的
        报文会被自己的 UDP 套接字收回来，凭空在好友列表里造出一个"自己"。
        """
        ip = str(peer_ip or "").strip()
        if not ip:
            return False
        # ★ 1.9.45：**对端在线表里有它 ⇒ 一定是别人**。
        #   §2.187 定的是「127.0.0.1 / 本机网卡地址 = 自己」，为了主界面双击
        #   自己走本地回显；但那条规则漏了一件事：两台引擎都跑在 loopback 上时
        #   （单机联调、tests/test_engine 的夹具就是），互相发的文字/文件会被
        #   全部吞进「和自己对话」—— 表现是对方一条都收不到，也没有任何报错。
        #   自己永远不会出现在 ``peers`` 里（自发报文在收端就被按指纹滤掉，
        #   见 ``_own_packets``），所以"在 peers 里"是很安全的反证。
        if ip in (getattr(self.service, "peers", None) or {}):
            return False
        if ip == "127.0.0.1" or ip.lower() == "localhost":
            return True
        return ip in set(getattr(self.service, "_local_ips", None) or ())

    def _self_echo(
        self,
        peer_ip: str,
        *,
        text: str = "",
        kind: MessageKind = MessageKind.TEXT,
        attachments: Optional[list[Attachment]] = None,
    ) -> Message:
        """「和自己对话」：不发网络，只按"已发送"落库 + 回显（§2.187）。

        走的是和真发送**同一条** ``_on_message``：进会话、写 ``linx.db``、
        ``callbacks.message`` 通知界面。所以聊天窗里的样子、历史记录、
        重启后还在 —— 全都跟发给别人一致。
        """
        msg = Message(
            peer_ip=peer_ip,
            text=text,
            direction=Direction.OUT,
            kind=kind,
            state=MessageState.SENT,
            peer_name=str(getattr(self.settings, "display_name", "") or ""),
            peer_host=str(getattr(self.service, "host_name", "") or ""),
            attachments=list(attachments or []),
        )
        self._record_outgoing(msg)
        return msg

    def _group_share_peers(self, group: dict) -> list[str]:
        configured = [str(ip or "").strip() for ip in (group.get("members") or [])
                      if str(ip or "").strip()]
        # ★ 1.8.38（§2.126）：群成员表里存的是**静态 IP**，虚机重启/换网卡
        #   后就是死地址。v138 真机日志：群 ttt 配 ``172.24.28.89``，而活跃
        #   原版是 ``172.25.2.50`` ⇒ 4 轮 0x9A 全打空、0x94 一条没发。
        #   补上「最近在群里说过话」的对端 IP，过期配置也能自动跟上。
        try:
            recent = self.service.recent_group_peer_ips()
            local = set(getattr(self.service, "_local_ips", None) or ())
        except Exception:                              # noqa: BLE001
            recent, local = [], set()
        for ip in recent:
            ip = str(ip or "").strip()
            if not ip or ip in configured or ip in local or ip.startswith("127."):
                continue
            configured.append(ip)
        return configured

    def _wire_gid_of(self, group: dict) -> str:
        return str(group.get("wire_gid") or "").strip().lower()

    def has_group_share_probe(self) -> bool:
        """手上有没有"对端自己那条 0x9A"可重放（§2.123）。

        没有就意味着「刷新」只能发那三条猜密钥的形态 —— 原版一条都不会理。
        界面据此给出**可操作**的提示：先去原版那台机打开「群共享文件」窗。
        """
        try:
            return bool(self.service._share_req_payload)   # noqa: SLF001
        except Exception:                                  # noqa: BLE001
            return False

    def request_group_share(self, group_id: str) -> bool:
        """打开群共享窗 / 点「刷新」：向群里要一次**群共享**清单。

        两条腿同时走（1.8.16 起，§2.104）：

        * **群通道 ``0x9A``** —— 协议上"正牌"的路，但 2026-11-11 实测证明它
          **走不通**：原版的 ``0x9A``/``0x9B`` 用它本机一个**不透明字段**当
          Blowfish 密钥（不是封套里那个 MAC），我们拿不到那个值 ⇒ 收不到、
          也解不开。详见 README §2.104。
        * **原版文件共享 ``0x94``** —— 逐成员问一次"你公开共享了哪些文件"，
          原版用**明文** ``0x95`` 回。这是目前唯一真能拿到内容的通道。

        ★ 1.8.11 曾把 ``0x94`` 这一腿删掉，理由是"用户看到的 PDF 是 haha 的
          **个人**共享，不是群共享"。撤销的前提是"群共享有自己独立的通道"，
          而 §2.104 已经证明那条通道在协议层就是坏的 —— 所以现在恢复，
          并且**在「来自于」列里标清楚**（``haha（文件共享）``），
          不再让它冒充群共享目录。

        ★ 1.8.29：``0x9A`` 的**明密各一份**都要发（见下面的注释）；封套 MAC
          也统一成 ``primary_mac()`` —— 原版按 MAC 去成员表认人，查不到整条丢。
        """
        group = groups_mod.find(self.groups(), group_id)
        if group is None:
            return False
        wire = self._wire_gid_of(group)
        if len(wire) != 8:
            return False
        # ★★ 1.8.29：``0x9A`` **明密各发一份**（"两种理论下都安全"的老办法）。
        #   我们一直发的是**加密**版（Ver 段第 6 字段写 32），但 §2.115 的
        #   反汇编显示原版解 ``0x9A`` 用的是 ``pkt+0xe4`` 那个字段 + 长度
        #   ``payload_len - 1``，这条链路对不上时它不会报错，直接**静默丢掉**
        #   —— 现象就是"复刻版永远看不到原版的群共享"。
        #   而 ``0x9B`` 已经实证**根本不加密**（§2.116），所以明文版 ``0x9A``
        #   同样有可能被它按明文直接读。两种都发，哪条能通就走哪条；
        #   多出来的那条最多被对端忽略，代价只是几十字节。
        #   每条用**各自的新 seq**：原版按 (发送方, gid, seq) 去重，同 seq
        #   的第二条会被当成重复报文吞掉。
        sent = False
        peers = self._group_share_peers(group)
        targets = [(ip, False) for ip in peers] + [("", True)]
        # 三种形态各发一份（哪一种原版肯认还没定，宁可多发几十字节）：
        #   ① 加密、声明 32、实发 32 —— 我们一直发的那种
        #   ② 加密、声明 32、实发 33 —— **照原版自己的报文原样**（`tail=b"\x00"`）
        #   ③ 明文、声明 0 —— 万一它对 `0x9A` 也像 `0x9B` 一样根本不加密
        variants = ((False, b""), (False, b"\x00"), (True, b""))
        # ★ 1.8.35（§2.123）：**回声重放**，最先发 —— 唯一不需要猜密钥的路。
        #   原版 0x9A 的密钥我们拿不到（§2.115），但它跨会话稳定 ⇒ 把对端
        #   自己那条 0x9A 的载荷原样塞回去，它自己解得开，就会回 0x9B（明文）。
        replayed = 0
        for ip in peers:
            # ★ 1.8.38（§2.126）：只借「别的原版」的载荷。把目标机自己发的
            #   0x9A 塞回去，真机实验 0/5 回包；借第三方的才 5/5 受理。
            payload = self.service.foreign_share_request_payload(ip)
            if not payload:
                continue
            sent = self.service.send_group_share_request(
                wire, self._next_group_seq(wire), ip,
                multicast=False, replay=payload,
            ) or sent
            replayed += 1
        # ★★ 1.8.39（§2.127）「最后一试」：**内置原版自己的 0x9A 密文凭证**。
        #   回声重放要有载荷，前提是「别的原版先发过 0x9A」；真机上只有
        #   虚机原版 A 在线时，这个前提往往不成立（v139 日志里 replayed=1
        #   也只是 A 自己那条，按 §2.126 的结论本来就不该发）。而静默基线
        #   实验已经证明：把原版 B 那 33 字节密文装进请求，A 就 5/5 回
        #   0xCC；换成我们自己加密的是 0/5。之前探针都是从**临时端口**发的，
        #   只拿到 0xCC、没拿到 0x9B —— 这一版改由程序自己绑定的 2425 走
        #   service 的发送链路，把「源端口 / 身份上下文」这个变量也补上。
        #   ⚠ 固定值来自抓包（本机原版 B），换机器可能失效；判据是日志里
        #     有没有「群共享报文【收】0x9B」。
        #   ★ 1.8.41（§2.130）：**每轮换一条**。凭证里含 seq，重发同一条
        #     从第二轮起就被原版当重复报文静默吞掉 —— v140 第二轮、v141
        #     整份日志都印证了这一点。四条都用完才回到第一条。
        pool = gmsg.ORIGINAL_SHARE_REQ_CREDENTIALS
        cred_idx = self._share_credential_round
        credential = gmsg.share_request_credential(cred_idx)
        credential_sent = 0
        if credential:
            self._share_credential_round = cred_idx + 1
            self.callbacks.emit(
                "log",
                f"群共享：本轮用内置凭证 #{cred_idx % len(pool) + 1}/{len(pool)}"
                "（每轮换一个 seq，避免原版去重）",
            )
            try:
                online_now = [str(ip) for ip in list(self.service.peers.keys())]
            except Exception:                          # noqa: BLE001
                online_now = []
            # 兜底在线表：首轮刷新时 _group_active_ips 可能还没记到 A，
            # 只按 peers 发会一个目标都没有，最后一试就白做了。
            cred_targets = [ip for ip in dict.fromkeys(peers + online_now)
                            if ip and not ip.startswith("127.")]
            for ip in cred_targets:
                if self.service.send_group_share_request(
                    wire, self._next_group_seq(wire), ip,
                    multicast=False, replay=credential,
                    replay_kind="内置凭证",
                ):
                    credential_sent += 1
                    sent = True
        for ip, cast in targets:
            for plain, tail in variants:
                sent = self.service.send_group_share_request(
                    wire, self._next_group_seq(wire), ip,
                    multicast=cast, plain=plain, tail=tail,
                ) or sent
        if sent:
            self.callbacks.emit(
                "log",
                f"群共享：已发 0x9A 请求（{len(peers)} 个成员 + 组播，"
                f"明文/加密各一份"
                + (f"、回声重放 {replayed} 份" if replayed else "")
                + (f"、内置凭证 {credential_sent} 份" if credential_sent else "")
                + "）",
            )
        # ★ 并行再问一次「公开文件共享清单」（0x94）。放在群通道之后发，
        #   不依赖它，也不影响它。
        #   ★ 成员表为空时退化成"问所有在线用户"：原版邀请过来的群，
        #     members 里可能只记了 MAC 而不是 IP，那就一个都问不到 ——
        #     §2.104 用户实测"看不到对方的共享"就是这种静默零命中。
        # ★ 1.8.38（§2.126）：旧写法 ``peers or online`` 会在「成员表非空、
        #   但里面的 IP 全是过期地址」时短路 —— 一个在线用户都问不到。
        #   v138 真机日志里连「已向 N 个在线成员询问文件共享清单」这行都没有
        #   （asked=0），公开共享这条唯一走明文的通道从头到尾没被用过。
        try:
            online = [str(ip) for ip in list(self.service.peers.keys())]
        except Exception:                              # noqa: BLE001
            online = []
        ask_list = list(dict.fromkeys(peers + online))
        asked = 0
        for ip in ask_list:
            peer = self.service.peers.get(ip)
            if peer is None:
                continue
            try:
                self.service.send_orig_share_request(peer, public=True)
                asked += 1
            except Exception:              # noqa: BLE001
                log.exception("向 %s 询问文件共享清单失败", ip)
        if asked:
            self.callbacks.emit(
                "log",
                f"群共享：已向 {asked} 个在线成员询问文件共享清单（0x94）",
            )
        return sent or asked > 0

    def request_group_share_download(self, group_id: str, entry: dict) -> bool:
        """群共享窗里**勾上**别人的条目点「下载」→ 发 ``0x9C`` 点名要那一份。

        ★ 1.8.28（§2.117）：原版点下载发的就是这条，载荷只有
          ``<gid>**<序号>_<时:分>``（**没有文件名**），所以要点名只能用
          ``0x9B`` 清单里那个序号 —— 它在解析时就存进 ``entry["seq"]`` 了。

        ★ 只有**群通道报来的**条目才有 ``seq``；``0x95`` 文件共享那条腿来的
          条目没有序号，调用方应退回 ``request_share_file()`` 按名字要。

        :returns: 有没有真发出去（没有 ``seq`` / 没有 ip 一律 ``False``）。
        """
        group = groups_mod.find(self.groups(), group_id)
        if group is None:
            return False
        item = dict(entry or {})
        ip = str(item.get("ip") or "").strip()
        if not ip or item.get("seq") is None:
            return False
        try:
            item_seq = int(item.get("seq"))
        except (TypeError, ValueError):
            return False
        wire = self._wire_gid_of(group)
        if len(wire) != 8:
            return False
        return self.service.send_group_share_download(
            wire, self._next_group_seq(wire), ip, item_seq, item.get("mtime")
        )

    def announce_group_share(self, group_id: str) -> bool:
        """「群文件共享设置」点确定后立刻报一次我这一份清单（``0x9B``）。"""
        group = groups_mod.find(self.groups(), group_id)
        if group is None:
            return False
        wire = self._wire_gid_of(group)
        if len(wire) != 8:
            return False
        seq = self._next_group_seq(wire)
        entries = self._group_share_local(group)
        sent = False
        for ip in self._group_share_peers(group):
            sent = self.service.send_group_share_list(
                wire, seq, entries, ip, multicast=False
            ) or sent
        return self.service.send_group_share_list(
            wire, seq, entries, multicast=True
        ) or sent

    def _on_group_share_request(self, gid: str, mac: str, ip: str) -> None:
        """群里有人要看清单 —— 只回**我们已经加入的群**，且只回自己那一列。"""
        group = groups_mod.find_by_wire(self.groups(), (gid or "").lower())
        if group is None:
            return
        wire = self._wire_gid_of(group)
        if len(wire) != 8:
            return
        seq = self._next_group_seq(wire)
        self.service.send_group_share_list(
            wire, seq, self._group_share_local(group), ip, multicast=False
        )

    def leave_group(self, group_id: str) -> bool:
        """退出一个群：先广播 ``0xC8``，再从本地群表移除（§2.106）。

        ★ 顺序不能反：要先拿到 ``wire_gid`` 和 ``seq`` 才能构包，移除之后
          ``groups_mod.find`` 就找不到了。

        ★ 本地移除是**立即**的（这个群马上从界面上消失），线上通知是
          "尽力而为"：组播通道没起来（原版占了 2425）时发不出去，群里其他人
          那边就看不到这一行 —— 返回 ``False`` 让界面如实提示，不要假装成功。
        """
        group = groups_mod.find(self.groups(), group_id)
        if group is None:
            return False
        wire = self._wire_gid_of(group)
        sent = False
        if len(wire) == 8:
            seq = self._next_group_seq(wire)
            sent = self.service.send_group_leave(wire, seq)
        self._remove_group(group_id, f"已退出群「{group.get('name', '')}」")
        return sent

    def _on_group_share_download(self, gid: str, key: str, ip: str) -> None:
        """群里有人点「下载」我们共享的某个条目（原版 ``0x9C``，§2.117）。

        载荷只有 ``<序号>_<时:分>``、**没有文件名**（实证 ``cdd364b1**2_10:24``），
        所以拿序号回查 ``_group_share_local()`` 里第 N 条 —— 那个列表的顺序
        就是 ``0x9B`` 里 0/1/2… 的顺序，两边必须一致。

        ★ 1.8.27（§2.117）：**回应方式实测拿到了** —— 共享方回的就是一条
        **标准点对点文件邀约**（``cmd=0x08200120`` = ``SENDMSG(0x20)`` |
        ``FILEATTACHOPT``），载荷是 §2.47 那套 ``序号:名:大小(hex):时间(hex):属性:``。
        换句话说 ``0x9C`` 只是个"点名"，数据面完全复用现有发送通路，
        不需要任何新报文格式 ⇒ 这里直接 ``send_files()`` 即可。
        """
        group = groups_mod.find_by_wire(self.groups(), (gid or "").lower())
        if group is None:
            log.info("群共享下载请求：gid=%s 不是本机的群，忽略（来自 %s）", gid, ip)
            return
        item_seq, hhmm = gmsg.parse_download_key(key)
        entries = self._group_share_local(group)
        entry = None
        if item_seq is not None and 0 <= item_seq < len(entries):
            entry = entries[item_seq]
        if entry is None:
            log.info(
                "群共享下载请求 %s（来自 %s）对不上本地清单：序号 %s，本机共 %d 条",
                key, ip, item_seq, len(entries),
            )
            self.callbacks.emit(
                "log", f"群共享：{ip} 要下载 {key}，本机清单里没有这一条"
            )
            return
        log.info(
            "群共享下载请求：%s 要「%s」（序号 %s，时:分 %s，路径 %s）",
            ip, entry.get("name"), item_seq, hhmm, entry.get("path"),
        )
        path = str(entry.get("path") or "")
        if not path or not os.path.exists(path):
            # 共享列表是缓存，磁盘上被删/改名很常见 —— 明说一句，别静默
            self.callbacks.emit(
                "log",
                f"群共享：{ip} 要下载「{entry.get('name')}」，但本机已找不到 "
                f"{path or '该文件'}（可能已被移动或删除）",
            )
            return
        try:
            self.send_files(ip, [path], text="")
        except Exception:  # noqa: BLE001 - 打包版槽异常完全静默，必须自己记
            log.exception("群共享下载：给 %s 发 %s 失败", ip, path)
            self.callbacks.emit("log", f"群共享：给 {ip} 发「{entry.get('name')}」失败")
            return
        try:
            self._bump_group_share_downloads(path, ip)
        except Exception:                  # noqa: BLE001
            log.exception("群共享下载次数累加失败")
        self.callbacks.emit(
            "log", f"群共享：已把「{entry.get('name')}」发给 {ip}，等对方接收"
        )

    def _bump_group_share_downloads(self, path: str, ip: str) -> int:
        """有人来下载本机共享出去的路径 ⇒ 那条群共享条目的「下载次数」+1。

        ★★ 1.8.40（§2.129）：以前**完全没有这段逻辑**。原版下载我们的群共享
          文件后 ``share_entries[i]["downs"]`` 仍是 0，于是我们回给它的
          ``0x9B`` 清单里次数也永远是 0 —— 用户看到「下载次数没增加」。

        群表在 ``settings.chat_groups`` 里，而引擎不持有 SettingsManager
        （§2.82），所以改完必须发 ``groups_changed`` 让 app 落盘，否则重启
        次数归零。按 **realpath** 匹配：同一个文件可能既在全局文件共享里、
        又在某个群的群共享里，两边都算一次下载。
        """
        target = os.path.realpath(str(path or ""))
        if not target:
            return 0
        bumped = 0
        for group in self.groups():
            changed = False
            for raw in list(group.get("share_entries") or []):
                if not isinstance(raw, dict):
                    continue
                p = str(raw.get("path") or "")
                if not p or os.path.realpath(p) != target:
                    continue
                try:
                    cur = int(str(raw.get("downs") or "0").strip() or "0")
                except ValueError:
                    cur = 0
                raw["downs"] = str(cur + 1)
                changed = True
                bumped += 1
                log.info(
                    "群共享下载次数：%s / %s %d → %d（来自 %s）",
                    group.get("name"), raw.get("name"), cur, cur + 1, ip,
                )
            if changed:
                self.settings.chat_groups = self.groups()
                self.callbacks.emit("groups_changed", group)
        return bumped

    def _on_group_share_ping(self, ip: str) -> None:
        """收到一条**解不开**的 ``0x9A``：盲答一份清单（§2.104 / §2.116）。

        原版加密 ``0x9A`` 用的密钥是它本机一个不透明字段（不在报文里），我们
        拿不到 ⇒ 永远解不出 gid。但"它想看群共享清单"这个意图从命令号就看得
        出来，所以不再等解密成功，直接答。

        ★ 1.8.26（§2.116）实测确认这条路是通的：我们回的 ``0x9B`` 是**明文
        + GBK**（不需要任何密钥），原版收到就显示 —— 只要封套第 3 段的 MAC
        是它成员表里认得的人（用 ``primary_mac()``，见
        :meth:`linx.net.service.LinxService.send_group_share_list`）。

        答给谁：
          * 先按"来源 IP 是我们哪个群的成员"筛，命中就只答那几个群；
          * 一个都没命中（成员表里记的是 MAC、或对端换了 IP）⇒ 退化成"每个群
            各答一份"，让对端按载荷里的 ``<gid>**`` 自己挑它认识的那个。
        代价是几条 UDP，比"永远空白"强。
        """
        wire_list: list[str] = []
        hit: list[dict] = []
        for group in self.groups():
            wire = self._wire_gid_of(group)
            if len(wire) != 8:
                continue
            if ip in self._group_share_peers(group):
                hit.append(group)
        if not hit:
            hit = [g for g in self.groups() if len(self._wire_gid_of(g)) == 8]
        for group in hit:
            wire = self._wire_gid_of(group)
            if wire in wire_list:
                continue
            wire_list.append(wire)
            self.service.send_group_share_list(
                wire,
                self._next_group_seq(wire),
                self._group_share_local(group),
                ip,
                multicast=False,
            )
        if wire_list:
            # ★ 1.8.25（§2.114）：**必须进文件日志**。`callbacks.emit("log")`
            #   只到状态栏（6 秒后就没），2026-11-13 那次用户报"群共享看不到"，
            #   我们从日志里根本看不出盲答到底发没发 —— 白查半天。
            log.info(
                "收到 %s 的群共享请求（0x9A 解不开），已盲答 %d 个群的清单"
                "（0x9B）：%s",
                ip, len(wire_list), ",".join(wire_list),
            )
            self.callbacks.emit(
                "log",
                f"收到 {ip} 的群共享请求（原版加密，解不开），已盲答 "
                f"{len(wire_list)} 个群的清单（0x9B）",
            )

    def _on_group_share_list(
        self, gid: str, mac: str, ip: str, text: str
    ) -> None:
        """收到一份群共享清单：按 (群, 来源 IP) 归并，刷新界面。

        ★ 1.8.25（§2.114）：原版正文是 **UTF-16** 的
        ``%d::%s::%d::%s::%s::%d``（条目之间 ``||``），先用
        `parse_share_items` 试一遍；不是本版的 ``FQGS1#`` 也能解。
        """
        entries = gmsg.parse_group_share_text(text)
        if entries is None:
            entries = gmsg.parse_share_items(text)
        if entries is None:
            # 两种格式都不是：如实记一行，不假装收到了。
            # 1.8.8 起 service 会把 UDP 原件和**解密后的明文**都落到
            # <工作目录>/unknown_cmd/，不用再让用户手工找样本（§2.94）。
            preview = (text or "").encode("gbk", "replace")[:24].hex(" ")
            self.callbacks.emit(
                "log",
                f"收到 {ip} 的群共享清单（无法识别的格式；"
                f"已存 unknown_cmd/，正文 {len(text or '')} 字符，"
                f"头 24 字节 {preview}）"
            )
            return
        group = groups_mod.find_by_wire(self.groups(), (gid or "").lower())
        if group is None:
            # ★ 1.8.29：**不许静默 return**（判据 §2.33）。原版报来的 gid
            #   和我们本地存的 wire 串对不上时，以前一声不吭 —— 用户看到的
            #   现象就是"清单明明收到了，窗口还是空的"，无从下手。
            self.callbacks.emit(
                "log",
                f"收到 {ip} 的群共享清单（{len(entries)} 条），"
                f"但本机没有群 {gid or '?'} —— 已忽略",
            )
            return
        peer = self.service.peers.get(ip)
        # ★ 1.8.29：四段形状，末段是**报文头昵称**（peer.name），不是群身份串
        who = self._share_from_text(
            peer.display_name if peer else "",
            (peer.host if peer else "") or "",
            ip,
            (peer.name if peer else "") or (mac or ""),
        )
        tagged: list[dict] = []
        for entry in entries:
            item = dict(entry)
            item["from"] = who
            item["ip"] = ip
            tagged.append(item)
        remote = dict(group.get("remote_share_entries") or {})
        remote[ip] = tagged
        group["remote_share_entries"] = remote
        # 收到就要说话：这条日志是"群共享到底通没通"的唯一现场证据
        # （打包版没有控制台，状态栏只闪 6 秒）。
        self.callbacks.emit(
            "log", f"群共享：收到 {who} 的 {len(tagged)} 条清单"
        )
        self.callbacks.emit("groups_changed", group)

    def group_share_entries(self, group_id: str) -> list[dict]:
        """给「群共享文件」窗的清单：本机 + 群通道报来的 + 成员的**文件共享**。

        ★ 1.8.11：**不再把 ``0x91/0x95`` 的个人文件共享并进来**。
          1.6.1 起这里做过一个"桥接"：原版回的公共共享清单（``_share_lists[ip]``）
          按 (IP, 文件名) 去重后并进群共享窗，当时的想法是"不用等原版私有群清单
          格式取证完成，也能让用户看见原版的共享"。实际效果是**误导**：
          2026-11-07 用户点了「刷新」，看到列表里那份 PDF，说
          「我刚刚刷新的时候看到的共享文件是 haha 用户单独的共享文件，
          不是群共享的目录」—— 那份 `习近平：…讲话_共产党员网.pdf` 确实是虚机
          原版的**个人文件共享**（``0x95`` 附加段 ``3::<名>::…``），跟群共享毫无
          关系。桥接撤销后：群共享窗 = 群共享（``0xAC`` / 本版 ``FQGS1#``），
          个人共享在「文件共享」窗里看，两边不再混。

        ★★ 1.8.16 改回"并进来"，但**带着来源标注**（§2.104）。
          2026-11-11 实测（虚机原版建群 tt11）：原版那个 ``0x9A`` 的密文我们
          **根本解不开**（密钥不是封套里的 MAC），所以"等群通道报清单"这条路
          在协议层就是断的 —— 撤销桥接的结果是群共享窗永远空白。现在明确：
          * 群通道报来的条目 → 「来自于」= 发送者昵称（不带后缀）
          * 文件共享通道来的条目 → 「来自于」= ``昵称（文件共享）``
          两者按 ``(ip, 文件名)`` 去重，群通道优先。
        """
        group = groups_mod.find(self.groups(), group_id)
        if group is None:
            return []
        out = self._group_share_local(group)
        # ★★ 1.8.43（§2.134）：去重键改成**只按文件名**，不再带 IP。
        #   用户 2026-11-16 截图：同 3 条（习近平 / 360Downloads / inetpub）出现
        #   **两遍**。原因不是"两个人都共享了"，而是 ``remote_share_entries``
        #   里存的是**旧 IP**（``172.25.2.50``）那份 0x9B 缓存，而 ``_share_lists``
        #   的 key 是当前 IP（``192.168.243.150``）—— ``(ip, 名字)`` 永远匹配不上，
        #   同一台机器的同一份清单就被并了两遍。虚机重启/换网卡后 IP 必变，
        #   这个键从一开始就不该带 IP（原版 0x9B 清单本身也是按名字排的）。
        seen: set[str] = {str(item.get("name") or "") for item in out}
        for _ip, entries in (group.get("remote_share_entries") or {}).items():
            for entry in entries or []:
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("name") or "")
                if name and name in seen:
                    continue
                if name:
                    seen.add(name)
                item = dict(entry)
                out.append(item)
        # ★ 兜底：群成员各自的「文件共享」清单（原版通道 0x94/0x95，明文）
        members = set(self._group_share_peers(group))
        for ip, entries in list(self._share_lists.items()):
            if ip not in members:
                continue
            peer = self.service.peers.get(ip)
            # ★ 1.8.29：四段形状（与原版一致），再挂来源后缀
            who = self._share_from_text(
                peer.display_name if peer else "",
                (peer.host if peer else "") or "",
                ip,
                (peer.name if peer else "") or "",
            )
            for entry in entries or []:
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("name") or "")
                if name in seen:
                    continue          # 群通道/本机已经报过，别重复显示
                item = dict(entry)
                item["from"] = f"{who}（文件共享）"
                item["ip"] = ip
                out.append(item)
        return out

    def _next_group_seq(self, wire_gid: str) -> int:
        """给群消息取一个单调递增的 ``seq``。

        规则（2026-11-05 实测 + 反汇编，README §2.89 ⑮⑯）：原版只收 ``seq``
        **不落后于本群水位**（水位是**全群一份、不看发送方**）的群消息：同值重复、
        比水位小的都会被**静默丢弃**，连界面提示都没有。所以：

        * 基数用**开机毫秒**（``time.monotonic()``），与原版的
          ``GetTickCount + rand(1..100)`` 同量级（反汇编 ``FUN_00912D90`` 实测，
          原版的值落在 140 万~600 万）。**不用** ``time.time()*1000``：
          那是 7 亿以上，高两个数量级，头几秒会把别人百万级的消息挡在门外
          （实测不会永久弄哑 —— 原版会用自己的周期广播把水位刷回来，见 §2.89 ⑯）；
        * 也不能用"每条 +1"的计数器：进程重启后归零，直接落到水位以下；
        * 再与「本群见过的最大的 seq + 1」取大：启动晚于别人时（开机毫秒更小）
          靠它兜住，别指望水位会自己清零 —— 实测静默 45 秒、连发 85 秒都不清。
        """
        boot_ms = int(time.monotonic() * 1000) & 0x7FFFFFFF
        last = self._group_seq.get(wire_gid, 0)
        # ★ 1.8.6：还要压过 ``0xCC`` 报的全局水位。虚机原版开机 3.5 小时就是
        #   1257 万，本机刚重启才几百万 —— 少了这一项，新群的消息全被静默丢。
        seq = max(boot_ms, last + 1, self._group_seq_floor + 1)
        self._group_seq[wire_gid] = seq
        return seq

    def _note_group_seq_floor(self, seq: int) -> None:
        """``0xCC`` 广播的全局群水位：发消息时 **seq 必须比它大**。

        这条不带 gid —— 原版的序号就是它自己的 ``GetTickCount``，是进程级的，
        同一网段里所有群共用。本机开机比虚机晚时，``time.monotonic()`` 远小于
        对端水位，光靠「本群见过的最大 seq」兜不住（新群刚建、水位还是 0）。
        """
        try:
            value = int(seq)
        except (TypeError, ValueError):
            return
        if value > self._group_seq_floor:
            self._group_seq_floor = value

    def _note_group_seq(self, wire_gid: str, seq: int) -> None:
        """记下群里的 ``seq`` 水位（只升不降）。

        原版只收 ``seq`` **不落后于**群内最新序号的消息，所以这个水位决定了我们
        发出去的东西会不会被静默丢弃（§2.89 ⑮）。心跳报文也走这里 —— 它们和
        文本共用同一套编号，靠它能很快摸到真实水位，不必等有人说话。
        """
        if seq > self._group_seq.get(wire_gid, 0):
            self._group_seq[wire_gid] = seq

    def _on_group_wire(
        self, msg: "gmsg.GroupMessage", ip: str
    ) -> None:
        """收到**原版通道**的群消息（组播，§2.89）：落到群会话。

        群消息里**只有** ``gid`` 和正文 —— 既没有群号也没有群名（群名在
        原版自己的配置里）。所以第一次听到某个 ``gid`` 时，就地建一个
        「原版群 <gid>」占位条目并写上 ``wire_gid``；用户想改名去「修改群资料」，
        改名不会丢 ``wire_gid``。
        """
        # ★ 1.9.91：被踢的人再发一条群消息就把自己加回来了 —— 用户实测
        #   「原版往群里发了个消息，两个复刻版群成员里都出现了原版用户」。
        #   被踢名单命中时不建群、不加人，但**消息照收照显示**（组播本来
        #   就屏蔽不了，原版也照样能看到对方说话）。
        gid = (msg.gid or "").strip().lower()
        # ★ 1.9.92：我已退/被踢的群，组播报文照收但**不建群、不显示** ——
        #   否则一条别人的群消息就把刚退掉的群重建回来（"退群了还能收到消息"）。
        if gid in self._left_groups:
            return
        kicked = self._is_kicked(gid, ip, msg.key)
        registry = self.groups()
        group = groups_mod.find_by_wire(registry, gid)
        changed = False
        if group is None:
            if kicked:
                return
            group = groups_mod.attach_wire(registry, gid, ip)
            changed = True
        elif not kicked and groups_mod.add_members(group, [ip]):
            changed = True
        if changed:
            self.settings.chat_groups = registry
            self.callbacks.emit("groups_changed", group)
            # ★ 1.9.70（§2.224）：**托盘/状态栏也报一声**。
            #   以前只有"系统行"落进那个群的会话 + 一条 log 回调，
            #   而状态栏默认是隐藏的 —— 用户当前看的是别的群/主窗时，
            #   这次退群就完全"没反应"（系统行在他没打开的那个群里）。
            try:
                self.send_to_tray_notice(
                    f"{host or leaver_mac or ip} 已退出群「{group.get('name', '')}」"
                )
            except Exception:                                # noqa: BLE001
                log.debug("托盘提示发送失败（不影响成员表）", exc_info=True)

        # 群消息封套第 3 段就是发送方 MAC，留着给成员列表显示（§2.85）。
        if str(msg.key or "").strip():
            self._group_macs[ip] = str(msg.key).upper()

        # 记水位：原版只收 seq 不落后于群内最新序号的消息，我们发的时候必须压过它。
        # 见 _next_group_seq 的注释。心跳那条路用 _note_group_seq。
        self._note_group_seq(msg.gid, msg.seq)

        # ★ 1.9.17（§2.157）：原版在群里发截图时，群通道那条 ``0x400023``
        #   的正文只有 ``/~#><tid><B~`` 占位标记（用户截图里的
        #   `` /~#>0e44fe72<B~`` 就是它），图数据随后走单播 ``0xC0`` 分块。
        #   以前这里一律建成 ``TEXT`` ⇒ 界面把标记原样显示成乱码；而收齐
        #   分块时又没有槽位 ⇒ 引擎另起一条**单聊** IMAGE 消息，用户就会
        #   「同时还收到了单聊信息」。两个毛病一起在这儿收口。
        image_tid, clean_text = split_marker(msg.text or "")
        # ★ 1.9.73（§2.227）：群报文封套里的名字是**登录名**，而原版显示的是
        #   **用户名**（没设才用登录名）。用户实测：原版设了"虚拟w10"，
        #   复刻版却显示"haha"（那是 Windows 登录名）。
        #   对端表里的 name 来自上线报文，才是用户名 —— 优先用它。
        sender_name = msg.sender_name or ""
        known = self.get_peer(ip) or (getattr(self.service, "peers", None) or {}).get(ip)
        if known is not None:
            shown = str(getattr(known, "name", "") or "").strip() \
                or str(getattr(known, "login_name", "") or "").strip()
            if shown:
                sender_name = shown
        out = Message(
            peer_ip=groups_mod.group_session_id(group["id"]),
            peer_name=group["name"],
            text=groups_mod.group_message_text(sender_name, clean_text),
            # ★ 1.8.7：原版群消息头 ``HOST(NICK)(MAC对话)`` 要用到报文头里的
            #   主机名 / 昵称 / MAC 和 UDP 源 IP。正文前缀保持原来的
            #   ``昵称: 正文``（聊天记录、老测试都依赖它），身份另存 note，
            #   messages 表本来就有这一列，重开窗口照样能渲染「对话」链接。
            note=groups_mod.group_wire_sender(
                msg.sender_host, sender_name, msg.key, ip
            ),
            direction=Direction.IN,
            kind=MessageKind.IMAGE if image_tid else MessageKind.TEXT,
            state=MessageState.ACKED,
            timestamp=groups_mod.now(),
        )
        self._on_message(out)
        if image_tid:
            # ★ 传 ip：按 tid 精确匹配会漏（v163 真机群里只剩时间戳），
            #   service 另记一份"同来源最近的群图消息"兜底（§2.158）。
            self.service.register_group_image_slot(image_tid, out, ip)

    def kick_group_members(
        self, group_id: str, ips: Iterable[str]
    ) -> tuple[int, list[str]]:
        """把若干人**移出群**并广播 ``0xC8`` 退群通知（§2.224）。

        ★ 1.9.70：以前「管理群成员 → 向选择的用户发送退群消息」**一条报文都不发**，
        只改本地名单还弹"已向 N 人发送退群消息"（和 §2.90 之前那个假邀请一模一样）。
        用户实测原版那边毫无反应，就是因为根本没发。

        原版语义：``0xC8`` 的正文与封套 MAC 都是**离开的那个人**（§2.106 的样本里
        两处 MAC 逐字节相同）。所以"踢人"和"自己退群"用同一条报文，只是身份不同。

        :return: ``(发出去的条数, 失败的 IP 列表)``
        """
        group = groups_mod.find(self.groups(), group_id)
        if group is None:
            return 0, list(ips)
        wire = (group.get("wire_gid") or "").strip().lower()
        if len(wire) != 8:
            return 0, list(ips)

        sent = 0
        failed: list[str] = []
        for ip in ips:
            ip = (ip or "").strip()
            if not ip:
                continue
            peer = self.get_peer(ip) or (
                getattr(self.service, "peers", None) or {}
            ).get(ip)
            # ★ 1.9.71（§2.225）：MAC 必须是被移出者**本人**的。
            #   回退顺序：群消息里学到的 → 任意入站报文封套里学到的。
            #   都没有就**不发** —— 以前会退化成我们自己的 MAC，原版收到后会
            #   打一行"XXX 离开了此群"却**不把他移出群**（用户实测），
            #   比不发更误导。
            mac = (
                self._group_macs.get(ip)
                or (getattr(self.service, "peer_macs", None) or {}).get(ip)
                or ""
            ).strip()
            if not mac:
                log.info("退群通知跳过 %s：还没学到他的 MAC", ip)
                failed.append(ip)
                continue
            host = str(getattr(peer, "host", "") or "")
            name = str(getattr(peer, "name", "") or "")
            seq = self._next_group_seq(wire)
            try:
                ok = self.service.send_group_leave(
                    wire, seq, ip=ip, multicast=True,
                    leaver_name=name, leaver_host=host, leaver_mac=mac,
                )
            except Exception:                                # noqa: BLE001
                log.exception("发送退群通知失败 ip=%s", ip)
                ok = False
            if ok:
                sent += 1
                groups_mod.remove_members(group, [ip])
                # ★ 1.9.91：记进踢出名单，挡住他接下来的 C6 / 群消息回加。
                self._kick_members(wire, [ip], [mac])
                self.settings.chat_groups = self.groups()
                self.callbacks.emit("groups_changed", group)
            else:
                failed.append(ip)
        if sent:
            self.callbacks.emit(
                "log",
                f"已发出 {sent} 条退群通知（群「{group.get('name', '')}」）",
            )
        return sent, failed

    def _kick_members(
        self, wire_gid: str, ips: Iterable[str], macs: Iterable[str] = ()
    ) -> None:
        """把成员记进群的踢出名单（按 MAC + IP 双记，任命中即视为被踢）。"""
        wire = (wire_gid or "").strip().lower()
        if len(wire) != 8:
            return
        bucket = self._group_kicked.setdefault(wire, {"mac": set(), "ip": set()})
        for mac in macs:
            value = str(mac or "").strip().upper()
            if value:
                bucket["mac"].add(value)
        for ip in ips:
            value = str(ip or "").strip()
            if value:
                bucket["ip"].add(value)

    def _is_kicked(
        self, wire_gid: str, ip: str = "", mac: str = ""
    ) -> bool:
        """这个来源是不是被踢出过该群 —— 是则不再把 TA 加回成员表。"""
        bucket = self._group_kicked.get((wire_gid or "").strip().lower()) or {}
        value = str(mac or "").strip().upper()
        if value and value in bucket.get("mac", set()):
            return True
        value = str(ip or "").strip()
        return bool(value and value in bucket.get("ip", set()))

    def _remove_group(self, group_id: str, reason: str) -> None:
        """把整个群从本地移除并广播 ``groups_changed``（被踢/退群共用）。"""
        registry = self.groups()
        group = groups_mod.find(registry, group_id)
        if group is None:
            return
        wire = str(group.get("wire_gid") or "").strip().lower()
        if wire:
            self._left_groups.add(wire)
        groups_mod.remove(registry, group_id)
        self.settings.chat_groups = registry
        self.callbacks.emit("groups_changed", group)
        self.callbacks.emit("log", reason)

    def _resolve_leaver_ip(
        self, group: dict, source_ip: str, envelope_mac: str, text: str
    ) -> str:
        """从 ``0xC8`` 的**离开者身份**反查成员 IP —— 绝不能拿报文源 IP 当离开者。

        ★ 1.9.90（§2.253）：退群通知的源 IP 是**发通知的人**，不是离开的人。
          自己退群时两者恰好一致，所以旧版一直没露馅；但群管理
          「向选择的用户发送退群消息」是**群主替被踢的人发** ——
          源 IP = 群主，离开者的 host/MAC 写在正文和封套里（§2.106 两处
          MAC 逐字节相同）。旧版 ``remove_members(group, [源IP])``
          于是把群主摘掉、把真正被踢的 deepos 留在群里（用户实测）。

        反查顺序（命中即止）：
          ① 正文/封套的 MAC → ``_group_macs`` / ``peer_macs`` 的 IP→MAC 表；
          ② 正文的主机名 → ``service.peers`` 里同主机的成员；
          ③ 若已知源 IP 的 MAC 且与离开者 MAC **不同** ⇒ 这是别人代发、
             离开者身份没学到 ⇒ 谁也不摘（宁可不动，也别误摘群主）；
          ④ 都没有线索（自退群 / 老报文）⇒ 回退源 IP，兼容旧行为。
        """
        host, body_mac, _sentence = gmsg.parse_leave_text(text)
        leaver_mac = (body_mac or envelope_mac or "").strip().upper()
        members = list(group.get("members") or [])
        peer_macs = getattr(self.service, "peer_macs", None) or {}

        if leaver_mac:
            for table in (self._group_macs, peer_macs):
                for member_ip in members:
                    if (table.get(member_ip) or "").strip().upper() == leaver_mac:
                        return member_ip
        if host:
            peers = getattr(self.service, "peers", None) or {}
            low = host.strip().lower()
            for member_ip in members:
                peer = peers.get(member_ip)
                peer_host = str(getattr(peer, "host", "") or "").strip().lower()
                if peer_host and peer_host == low:
                    return member_ip

        source_mac = (
            self._group_macs.get(source_ip) or peer_macs.get(source_ip) or ""
        ).strip().upper()
        if leaver_mac and source_mac and source_mac != leaver_mac:
            return ""
        return source_ip

    def _on_group_member_leave(
        self, wire_gid: str, seq: int, ip: str, mac: str, text: str
    ) -> None:
        """收到**群成员退群通知**（``0xC8``，§2.98）。

        明文（``dist_v112`` 抓包实测）：``(PC-PEER)(1A1B1C1D1E1F) 离开了此群.``
        —— 主机名和 MAC 都是**离开的那个人**的。注意 ``ip``（报文源）在
        "群主踢人"时是**群主**，离开者要靠 :meth:`_resolve_leaver_ip` 反查。

        做两件事：
          ① 把这个人从成员表摘掉（否则群窗口成员列表里一直挂着个不在的人；
             用户上一轮就是被这个假象误导，以为"退的是新群"）；
          ② 在群会话里落一条 ``kind=SYSTEM`` 的系统行，**原文照抄**，
             一个字都不改 —— 原版自己也是这么显示的。
        """
        self._note_group_seq(wire_gid, seq)
        registry = self.groups()
        group = groups_mod.find_by_wire(registry, wire_gid)
        if group is None:
            return
        host, leaver_mac, _sentence = gmsg.parse_leave_text(text)
        leaver_mac = (leaver_mac or mac or "").strip().upper()

        # ★ 1.9.91（§2.254）：离开者**是我** ⇒ 我是被踢的，得把整个群退掉。
        #   旧版只尝试从成员表摘"离开者"，可我自己的 IP 根本不在我这份成员表里
        #   （表里只放别人）⇒ 一动不动、群还在、还每 5 秒发 C6 说自己在线，
        #   群主那边又把我加回来 —— 用户实测「两个复刻版用户还在群里」。
        #   原版收到指向自己的退群通知就是退群，照做。
        my_mac = primary_mac().strip().upper()
        my_host = str(getattr(self.service, "host_name", "") or "").strip().lower()
        # MAC 是主判据；主机名只在正文没带 MAC 时才兜底 —— 局域网里两台机器
        # 重名很常见，光凭 host 就自退会把无辜的人误踢出群。
        if (leaver_mac and my_mac and leaver_mac == my_mac) or (
            not leaver_mac and host and my_host
            and host.strip().lower() == my_host
        ):
            self._kick_members(wire_gid, [], [leaver_mac])
            self._remove_group(
                group["id"], f"你已被移出群「{group.get('name', '')}」"
            )
            return

        leaver_ip = self._resolve_leaver_ip(group, ip, mac, text)
        # 踢出名单先记上 —— 就算这次没摘掉（成员表对不上），之后他的
        # C6 心跳 / 群消息也别想把自己加回来。
        self._kick_members(wire_gid, [leaver_ip], [leaver_mac])
        changed = bool(leaver_ip) and groups_mod.remove_members(group, [leaver_ip]) > 0
        if changed and str(mac or "").strip():
            self._group_macs.pop(leaver_ip, None)
        self.callbacks.emit(
            "log",
            f"群 {wire_gid} 成员退群："
            f"{host or leaver_mac or ip}（{leaver_mac or mac or '未知MAC'}）"
            f" @{leaver_ip or ip}",
        )
        if changed:
            self.settings.chat_groups = registry
            self.callbacks.emit("groups_changed", group)

        out = Message(
            peer_ip=groups_mod.group_session_id(group["id"]),
            peer_name=group["name"],
            text=(text or "").strip(),
            direction=Direction.IN,
            kind=MessageKind.SYSTEM,
            state=MessageState.ACKED,
            timestamp=groups_mod.now(),
        )
        self._on_message(out)
        # ``_on_message`` 会**跳过** SYSTEM 不写库（那里是给会话内提示用的），
        # 但"谁退群了"是得能查的 —— 与聊天窗"本地提示进历史库"同一口径。
        if self.settings.save_history:
            try:
                self.history.add_message(out)
            except Exception:  # noqa: BLE001 - 记不进去不该影响群收发
                log.exception("写入群成员变动记录失败")

    # ------------------------------------------------------------------
    # 加群邀请（原版 0xC5 / 0xC9，§2.90）
    # ------------------------------------------------------------------

    def _on_group_invite(self, invite, ip: str) -> None:
        """收到别人的加群邀请 —— **只通知界面**，入不入由用户决定。

        ★ 为什么不自动入群：这是别人（群主）把群资料塞过来，自动收下就等于
        任何人往局域网里丢一条报文就能往你的群列表里加东西。原版也是弹框问。
        """
        self.callbacks.emit("group_invite", invite, ip)

    def accept_group_invite(self, invite, ip: str) -> dict:
        """接受一条加群邀请：在本地建出（或补齐）那个群。

        :return: 落地后的群 dict（已写进 ``settings.chat_groups``）。

        ★ 群资料的全部来源就是这条报文：群号、群名、群主都在里面（§2.90）。
        群**成员**表不在里面 —— 原版也不发成员表，它靠群消息里"谁在说话"
        慢慢长出来。所以这里只把发邀请的那位（群主）记进去，
        后续每收到一条群消息，:meth:`_on_group_wire` 会把发言人补进成员表。
        """
        # 重新接受邀请 = 重新入群：清掉"已退出/被踢"标记，否则群消息
        # 会被 `_on_group_wire` 当成已退群一律丢掉（§2.255）。
        self._left_groups.discard((invite.wire_gid or "").strip().lower())
        registry = self.groups()
        group = groups_mod.find_by_wire(registry, invite.wire_gid)
        if group is None:
            group = groups_mod.create(
                registry,
                invite.name or f"原版群 {invite.wire_gid}",
                owner=invite.owner_display,
            )
            group["wire_gid"] = invite.wire_gid
        else:
            # 已有的群：只在还是占位名时才改名，别覆盖用户自己改过的
            if invite.name and group.get("name", "").startswith("原版群 "):
                group["name"] = invite.name
        # 群号码是原版分配的 10 位十进制数，比我们本地推的那个准
        if invite.number:
            group["no"] = invite.number
        groups_mod.add_members(group, [ip])
        self.settings.chat_groups = registry
        self.callbacks.emit("groups_changed", group)
        return group

    # ------------------------------------------------------------------
    # 文件共享（§2.83 私有通道 + §2.84 原版通道）
    #
    # 同一颗按钮、同一个窗口，底下跑**两条通道**：
    #   * 对端是「邻讯」 → `0x7E/0x7F`（JSON，能带下载次数/来源）
    #   * 对端是原版飞秋     → `0x94/0x95/0x90/0x91/0x92`
    # 我们**不知道对端是谁**，所以两条一起问，答案按文件名归并去重 ——
    # 对端只认其中一条，另一条被它当未知命令静默丢掉（§2.84 实测）。
    # ------------------------------------------------------------------

    def share_items(self) -> list[str]:
        """「文件共享」窗看到的条目（绝对路径）—— **文件或文件夹都行，可以多个**。

        ★ 原版的根清单就是这么来的：实测样本里一个 ``software`` 目录和一个
        ``a.txt`` 文件出现在**同一层**（``||`` 隔开），说明它是"共享**列表**"，
        不是"共享**目录**"。1.6.5 只支持一个目录是本项目自己的简化，用户
        2026-10-27 明确否掉："只能共享文件夹，无法共享单个文件，
        也无法共享多个文件夹和文件。"

        老配置（只有 ``share_dir``）照样算一条，不用迁移脚本。

        ★★ 1.8.42（§2.131）：**这里只放「文件共享」设置里的条目，绝不含群共享**。
        2026-11-16 用户实测：复刻版点「文件共享」按钮，表里出现了 ttt 群共享
        的内容，而原版没有这个现象 —— 根因是 1.8.7 把 ``group.share_paths``
        并进了这份清单，本机文件共享窗直接读的就是它。群共享与文件共享在原版
        里是两套互不相干的视图，对外应答另走 :meth:`published_share_items`。
        """
        items: list[str] = []
        if self.settings.share_enabled:
            raw = [str(p or "").strip() for p in (self.settings.share_items or [])]
            items = [p for p in raw if p]
            if not items:
                legacy = str(self.settings.share_dir or "").strip()
                items = [legacy] if legacy else []
        return [p for p in items if os.path.exists(p)]

    def published_share_items(self) -> list[str]:
        """对端走**文件共享通道**（``0x94/0x95/0x96/0x93/0x7C/0x7E``）时看到的清单。

        ★★ 1.8.43（§2.134）：**就是「文件共享」设置里的条目，一条群共享路径都不含。**
        1.8.42 曾把各群 ``share_paths`` 并进来，想让原版能通过 ``0x96`` 进群共享
        目录 —— 方向错了，后果很直接：2026-11-16 用户实测「在 ttt 群里设置的
        群共享文件，原版查看**文件共享**时也出现了，原版应该只能在 ttt 群共享里
        看到」。日志里那份 ``0x95`` 只有 3 项（``信创PDF…7z`` / ``Android`` /
        ``soft``）就是 ttt 的三条群共享路径。

        原版是**两套通道**：群共享窗走 ``0x9A/0x9B/0x9C``，进目录走 **``0x98``**
        （不是 ``0x96``，见 ``unknown_cmd/0x0098_01.bin``：``2::22:20::\\soft``）；
        文件共享窗才走 ``0x90/0x91/0x94/0x95/0x96``。串台比"进不去"更糟：
        用户会在**不该出现的地方**看到别人的群共享。
        """
        return list(self.share_items())

    def group_share_items(self) -> list[str]:
        """各群 ``share_paths`` 的合集（**只给群共享通道**用，别拿去答 ``0x94``）。"""
        items: list[str] = []
        for group in self.groups():
            for raw_path in (group.get("share_paths") or []):
                path = str(raw_path or "").strip()
                if path and path not in items:
                    items.append(path)
        return [p for p in items if os.path.exists(p)]

    def share_entries(self) -> list[dict]:
        """本机「文件共享」窗看到的**根清单** —— 每个共享条目一条（§2.84）。

        共享 ``d:\\soft`` ⇒ 别人看到的是一条 ``soft/``（双击进去看明细）；
        再共享一个 ``d:\\a.txt`` ⇒ 根清单里多一条 ``a.txt``（双击/下载直接拿文件）。
        """
        return [
            entry
            for entry in (share_io.item_entry(path) for path in self.share_items())
            if entry
        ]

    def published_share_entries(self) -> list[dict]:
        """对端来问 ``0x94`` / 要进根目录 ``0x96`` 时回的那份（**只含文件共享**）。"""
        return [
            entry
            for entry in (
                share_io.item_entry(path) for path in self.published_share_items()
            )
            if entry
        ]

    def share_children(self, rel_path: str = "") -> list[dict]:
        """共享里某一层的明细（``rel_path`` = 某个共享条目的名字，或它的子目录）。"""
        folder = self._resolve_share_subdir(rel_path)
        if folder is None or not os.path.isdir(folder):
            return []
        return share_io.list_entries(folder)

    def share_path(self, rel_path: str = "") -> Optional[str]:
        """共享里某一层（或某个条目）的**绝对路径**；越界/不存在 → ``None``。

        给界面用（本机那一列双击文件时要在资源管理器里定位它）。走的是
        和 :meth:`share_children` 同一道逐段 ``realpath`` 闸，不是裸拼路径。
        """
        return self._resolve_share_subdir(rel_path)

    def share_password(self) -> str:
        """我设的共享密码（空 = 谁都能看）。"""
        return str(getattr(self.settings, "share_password", "") or "")

    def request_share_list(self, ip: str, *, need_password: bool = False) -> bool:
        """向对端要共享清单（两条通道同时问）。

        :param need_password: 还要走"带密码"那一路（``0x90``）。用户点过
            「输入密码…」之后才需要 —— 公开窗口本身只要 ``0x94``。
        """
        peer = self.service.peers.get(ip)
        if peer is None:
            return False
        self.service.send_share_request(peer)          # 本版私有 0x7E
        self.service.send_orig_share_request(peer, public=True)   # 原版 0x94
        if need_password:
            self.service.send_orig_share_request(peer, public=False)  # 原版 0x90
        return True

    def submit_share_password(self, ip: str, password: str) -> bool:
        """把共享密码交给对端。

        ★ 1.7.1：**只发 ``0x92``，之后什么都不用再发。**
        反汇编查实（README §2.84 ⑭）：原版收到 ``0x92``、``wcscmp`` 通过后，
        自己就会回 ``0x91`` + 整份清单（0x6FC8xx 那段拼完就 `send(peer,0x91,…)`），
        不需要我们再要一次。

        1.6.9 及以前这里在发完密码后又补了**两条 ``0x90``**（一条空的、一条把
        密码挂在附加段上）。那是当时的猜测（"不知道原版认哪条"），后果很糟：
        那条**空的** ``0x90`` 落到原版那儿就是"这个 IP 又交了一次空密码"，
        于是它回 ``Error:Password not correct!`` —— 用户明明输对了，界面却
        显示"共享密码不正确"（2026-10-27 报障）。原版自己的客户端从头到尾
        只发一条 ``0x92``，我们照做。
        """
        peer = self.service.peers.get(ip)
        if peer is None:
            return False
        self.service.send_share_password(peer, password)
        # 本版对端还要走私有通道再问一次：它的 ``0x7F`` 应答带着路径信息，
        # 原版不认这条（当未知命令丢掉），发出去没有副作用。
        self.service.send_share_request(peer)
        return True

    def clear_share_list(self, ip: str) -> list[dict]:
        """清空对端的清单缓存（点「刷新」时先清，否则删掉的文件会一直留在表里）。"""
        self._share_lists[ip] = []
        return []

    def share_list_of(self, ip: str) -> list[dict]:
        """上次拿到的对端共享清单（没请求过就是空表）。"""
        return list(self._share_lists.get(ip) or [])

    def share_lists(self) -> dict[str, list]:
        """所有已知对端的清单 ``{ip: [条目]}``（共享窗摊平成一张表用）。

        返回**浅拷贝的外层**：界面遍历时增删它不会踩到网络线程正在改的 dict。
        """
        return {ip: list(items or []) for ip, items in self._share_lists.items()}

    def request_share_file(self, ip: str, name: str, rel_path: str = "") -> bool:
        """从对端共享目录里下载一个文件（**本版之间**，走 ``0x7C``）。

        ``rel_path`` = 这个文件所在那层**相对共享根**的路径（根上为空）。
        共享改成"一条目录、双击进去"之后，子目录里的文件按名字在根下是
        找不到的，所以路径必须一起发。

        对方收到请求后会**主动发文件邀约**（复用整套文件传输）。邀约到达时
        和其它文件**完全一样**：进右侧接收区，由用户自己选接收 / 另存 / 拒收
        （1.6.4 起；以前会自动收下，用户明确要求改掉）。

        ★ 原版飞秋不认这条私有命令，对它要改用 :meth:`request_share_download`
        （``0x93``，§2.84）。界面按条目的 ``source`` 字段分流，不会走错。
        """
        peer = self.service.peers.get(ip)
        name = (name or "").strip()
        if peer is None or not name:
            return False
        self._share_pending[(ip, name)] = time.time()
        self.service.send_share_get(peer, name, rel_path)
        return True

    def request_share_download(
        self, ip: str, index: int, hhmm: str = "", name: str = ""
    ) -> bool:
        """点「下载」下**原版飞秋**共享清单里的某一项（``0x93``，§2.84）。

        和 :meth:`request_share_file` 是两条腿：那条走本版的 ``0x7C``（能指定
        任意目录、不要求对端设置共享），这条走原版命令（只能拿对方在飞秋里
        真设过共享的东西）。界面按条目的 ``source`` 字段选腿。

        ``name`` 只用来种 ``_share_pending`` 标记 —— 原版收到 ``0x93`` 后
        **主动发文件邀约**（push 模型，§2.46），邀约到达时靠这个名字在日志里
        认一句"这是你刚点的那一项"。**不替用户点接收**（1.6.4，用户要求）。
        """
        peer = self.service.peers.get(ip)
        if peer is None or index < 0:
            return False
        if name:
            self._share_pending[(ip, name.strip())] = time.time()
        self.service.send_share_download(peer, index, hhmm)
        return True

    def request_share_open_dir(
        self, ip: str, index: int, hhmm: str = "", rel_path: str = ""
    ) -> bool:
        """双击原版共享清单里的目录行 → 请它回该目录下一层的清单（``0x98``）。

        ``rel_path`` 是**相对共享根的路径**（``subdir`` 或 ``a\\b``，不带前导
        反斜杠 —— 发送方法会补）。对端回的 ``0x99``（原版）或 ``0x95``（老写法）
        都会走正常的条目汇聚流程，所以调用方只需要等 ``share_list`` 回调。
        """
        peer = self.service.peers.get(ip)
        if peer is None or index < 0 or not (rel_path or "").strip():
            return False
        self.service.send_share_open_dir(peer, index, hhmm, rel_path)
        return True

    def request_share_dir(self, ip: str, rel_path: str) -> bool:
        """向**本版**对端要某个目录的下一层（私有 ``0x7E`` 带路径）。

        和 :meth:`request_share_open_dir` 是一对：那条走原版 ``0x96``，
        这条走我们自己的命令。两条都只是"进目录"，不下载。
        """
        peer = self.service.peers.get(ip)
        if peer is None or not (rel_path or "").strip():
            return False
        self.service.send_share_request(peer, rel_path)
        return True

    # ---- 应答别人的请求 ----

    #  ★ 1.9.2（§2.138）：这里原来有个 ``_share_payload_entries()``，把清单编成
    #  「一条一个报文」的载荷列表。已删除 —— 那个形状会让原版把整层清单**覆盖
    #  成最后一条**（用户实测 159 项只显示 1 项）。现在统一走
    #  :meth:`_send_entries` → :func:`share_proto.encode_answers`（合并报文）。

    @staticmethod
    def _tagged(entries: list, folder: str) -> list[dict]:
        """给条目补一份 ``path``（绝对路径），只留在内存里，**不上线**。

        ``encode_entry`` 只取它认识的字段，多一个 ``path`` 不会被发出去；
        有了它，下载时就不用再拿"名字"去共享根下猜 —— 子目录里的文件按
        名字是猜不到的（``resolve`` 只认第一层）。

        条目自己带 ``path`` 时以它为准：根清单那一条（共享目录本身）就是这种，
        它的名字是目录名，拼 ``folder + name`` 会得到错的位置。
        """
        tagged: list[dict] = []
        for entry in entries:
            item = dict(entry)
            item["path"] = str(item.get("path") or "") or os.path.join(
                folder or "", str(item.get("name") or "")
            )
            tagged.append(item)
        return tagged

    def _note_served(self, ip: str, rel_path: str, entries: list[dict]) -> list[dict]:
        """记下"我刚把这一层清单发给了 ``ip``"，供它点下载时按序号 + 时间找回。

        ★★ 1.9.3（§2.140）：**按层记**，不是只记最后一层。同一个对端可能先后
        拿到根清单和几个子目录清单，原版手里的序号属于哪一层只有"序号 + 时间"
        一起看才分得清；只留最后一层会把请求解错层（§2.140 的实测就是解到了
        ``..`` 上，然后被守卫丢掉）。

        ``_served_lists[ip]`` 仍然保留 = "最近那一层"，别处（群共享路径归一化）
        还按它取序号。
        """
        self._served_lists[ip] = entries
        layers = self._served_layers.setdefault(ip, [])
        layers[:] = [item for item in layers if item[0] != rel_path]
        layers.append((rel_path or "", entries))
        # 只留最近 8 层：翻十层深的目录再回头点下载的是极端情况，留个上限免得
        # 一个长命进程把每一层的老清单都钉在内存里。
        del layers[:-8]
        return entries

    def _served_layer_lists(self, ip: str) -> list[list[dict]]:
        """这个对端拿到过的清单，**最近的排在前面**（用来按序号 + 时间找回）。"""
        layers = self._served_layers.get(ip) or []
        found = [entries for _rel, entries in reversed(layers)]
        if not found:
            found = [self._served_lists.get(ip) or self.published_share_entries()]
        return found

    def _verify_share_password(self, ip: str) -> bool:
        """这个 IP 是否已通过共享密码（10 分钟内有效）。"""
        stamp = self._share_ok.get(ip) or 0.0
        if stamp and time.time() - stamp < 600:
            return True
        self._share_ok.pop(ip, None)
        return False

    def _share_unlocked(self, ip: str) -> bool:
        """密码闸的**唯一判据**：没设密码，或这个 IP 已经验证过。

        ★ 凡是"会把共享内容漏出去"的入口都得过这道闸 —— 要清单（``0x7E`` /
        ``0x90`` / ``0x94``）、进目录（``0x96``）、下载（``0x7C`` / ``0x93``）。
        1.6.6 及以前只有"要清单"那一路问了密码，其余几路谁都能走：
        知道文件名就能把设了密码的共享**直接下走**（§2.85）。
        """
        return (not self.share_password()) or self._verify_share_password(ip)

    def _tell_needs_password(self, ip: str) -> None:
        """把"要密码"同时从两条通道回过去（对端认哪条算哪条）。"""
        peer = self.service.peers.get(ip)
        if peer is None:
            return
        self.service.send_share_answer(
            peer, share_proto.encode_error(share_proto.ERR_INPUT_PASSWORD), public=False
        )
        self.service.send_share_list_error(peer, share_proto.ERR_INPUT_PASSWORD)

    def _answer_share(self, ip: str, *, public: bool, payload: str = "") -> None:
        """原版要列表 —— 有密码且未验证就回错误串，否则逐条回条目。

        ``payload`` 是请求的**原始附加段**：有的客户端会把密码直接捎在
        ``0x90`` 里（不是先 ``0x92`` 再问），看到了就先认它一次。

        ★ 1.6.9：**没有共享也必须回一条"空清单"**。以前这里
        ``if not share_enabled: return``，注释写的"原版什么都不回，它那边显示
        没有共享文件"是**错的** —— 用户实测：对方点「查看对方通过飞秋共享的
        文件」，弹的是
        `请求共享文件信息失败！可能用户已下线,或网络原因!`
        原版是**等应答超时**才这么说的，所以"不回"等于告诉对方"我不在线（§2.85 ⑬）"。
        """
        peer = self.service.peers.get(ip)
        if peer is None:
            return
        # ★ 「一项都没有」要**先判**，而且必须在密码闸之前：没有东西可看时让
        #   对方去输密码，输完还是一片空，比直接说"没有"更糟。``share_items()``
        #   是个便宜的调用（只看存在性，不算目录大小），放在这里没有性能问题。
        if not self.published_share_items():
            self.service.send_share_answer(peer, share_proto.EMPTY_ANSWER, public=public)
            self.callbacks.emit("log", f"{ip} 要看共享文件，但我这边一项都没有（回空清单）")
            return
        password = self.share_password()
        if password and not self._verify_share_password(ip):
            if payload and self._password_matches(payload, password):
                self._share_ok[ip] = time.time()
                self.callbacks.emit("log", f"{ip} 的共享密码正确（随 0x90 捎带）")
            else:
                self.service.send_share_answer(
                    peer, share_proto.encode_error(share_proto.ERR_INPUT_PASSWORD),
                    public=public,
                )
                self.callbacks.emit("log", f"{ip} 要共享列表，但我的共享设了密码")
                return
        entries = self.published_share_entries()
        if not entries:
            # 兜底：``share_items()`` 有、但一条都编不出来（路径刚好全失效）
            self.service.send_share_answer(peer, share_proto.EMPTY_ANSWER, public=public)
            self.callbacks.emit("log", f"{ip} 要看共享文件，但我这边一项都没有（回空清单）")
            return
        self._note_served(ip, "", self._tagged(entries, ""))
        self._send_entries(peer, entries, public=public)
        self.callbacks.emit(
            "log", f"{ip} 要看共享文件，回给他 {len(entries)} 项（原版通道）"
        )

    def _send_entries(
        self,
        peer,
        entries: list[dict],
        *,
        public: bool = True,
        commanded: Optional[int] = None,
    ) -> int:
        """把一批条目**合并成报文**发给对端，返回条目条数与前缀日志。

        ★★ 1.9.2（§2.138）：**所有条目塞进同一个报文**，条目之间 ``||``。
        以前这里是"一条条目一个报文"，理由是 1.6.3 量到"原版两种都认" ——
        但那次只在**根清单只有 1 条**时验过。用户实测把真相逼出来了：
        原版进我们的共享目录，159 项只显示最后一项 —— 因为它把**每个**
        ``0x99`` 报文当成"这个目录的完整清单"，一条一个报文 = 覆盖 159 次。
        """
        payloads = share_proto.encode_answers(entries)
        for payload in payloads:
            self.service.send_share_answer(
                peer, payload, public=public, command=commanded,
            )
        return len(payloads)

    def _on_share_public(self, ip: str) -> None:
        """``0x94``：公开（无密码）列表。"""
        self._answer_share(ip, public=True)

    def _on_orig_share_list(self, ip: str, payload: str = "") -> None:
        """``0x90``：走密码那一路的列表请求（附加段可能捎带着密码）。"""
        self._answer_share(ip, public=False, payload=payload)

    @staticmethod
    def _password_matches(payload: str, expected: str, raw: bytes = b"") -> bool:
        """对端交来的**原始附加段**里有没有那个密码（§2.84/§2.86）。

        ★★ 1.7.5 更正：**线上不是明文，是逐字节 ``^0x7F`` 加扰过的。**
        上面那段"没有加密"的结论是 1.7.4 之前基于"服务端只做一次字符串比较"
        推出来的 —— 比较确实是明文比较，但**客户端发之前先加扰了**，
        所以"我们发明文"永远对不上。判决实验（2026-10-31，§2.86 ⑲）：
        用户在原版里输 ``22``，我们收到 ``4d 4d``（"MM"），``0x32^0x7F=0x4D``；
        再对上"共享端密码两个空格 → ``5f 5f``"，``0x20^0x7F=0x5F``。
        两个样本四个字节全中，不是巧合。

        所以现在**两种解读都认**（都要能过）：
        ① 明文（本版 1.7.4 及更早、第三方客户端）；
        ② 加扰（原版、本版 1.7.5+）。

        ★ 为什么要"逐段比"而不是只比第一段：飞秋的附加段是 ``\0`` 分隔的多段，
        第三方客户端可能把密码放在**第几段**不好说（实测有客户端正文空着、
        密码放第二段）。1.6.6 及以前用 ``extra_scalar``（只取第一段）比，
        于是对端明明输对了也一直被当成"密码不符" —— 用户报的就是这个。
        后面那轮宽松比较只对**非原版**客户端生效，兜住它们的花样。

        ★★ 1.7.3：**期望值不许 strip**。用户实测密码"就是两个空格"，
        而这里原本写的是 ``expected = (expected or "").strip()`` —— 两个空格
        被裁成空串，紧跟着的 ``if not expected: return False`` 直接判死。
        也就是说**我们自己当共享方时，也永远没人能用两个空格的密码进得来**，
        跟用户碰到的客户端问题是同一个病根。原版是 ``wcscmp`` 精确比较、
        不裁剪（§2.84 ⑭），我们照做：第 1 轮整段精确比，一个字节都不动。
        """
        expected = expected or ""
        if not expected:
            return False
        # ★ 1.7.5：先试**明文**，再试**加扰后**的解读。
        #   原版把密码逐字节 ``^0x7F`` 才发出来（§2.86 ⑲），我们过去只按明文比，
        #   于是"原版来访问我们的加密共享"这条路**从来就没通过**——用户看到的
        #   "密码不正确"就是这么来的。两种都要认：本版 1.7.4 及更早发的是明文，
        #   原版/新版发的是加扰的。
        texts = [str(payload or "")]
        # 没带原始字节（老调用方/单测直接喂字符串）时，用 GBK 把字符串还原成
        # 字节再解扰 —— ASCII 口令这样已经够准，中文口令会回退成 latin-1，
        # 只有当对端是原版、且密码含中文时才需要真实字节（那时 service 会传）。
        if not raw:
            raw = str(payload or "").encode("gbk", errors="replace")
        decoded = share_proto.unmask_password(raw)
        if decoded and decoded != texts[0]:
            texts.append(decoded)
        for text in texts:
            if _password_hit(text, expected):
                return True
        return False

    def _count_pwd_try(self, ip: str) -> int:
        """记一次 ``0x92``，返回"最近 600 秒内这是第几次"（§2.84 ⑭）。

        ★ 原版是**收到就算一次**，不看对不对：反汇编 0x6FC48B 起先拿
        ``GetTickCount() - 记录时间`` 跟 600000 比，再拿计数跟 10 比，
        都满足就回 ``Error:Password try too much!`` 并直接 return。
        我们照抄这个口径，别自作聪明改成"只记失败的"—— 那样对端狂点
        「确定」时我们不会像原版那样刹车，行为就不一致了。
        """
        now = time.time()
        stamps = [t for t in (self._pwd_tries.get(ip) or []) if now - t < share_proto.PWD_WINDOW_SEC]
        stamps.append(now)
        self._pwd_tries[ip] = stamps
        return len(stamps)

    def _on_share_password(self, ip: str, payload: str, raw: bytes = b"") -> None:
        """``0x92``：对方交来共享密码。

        :param payload: 按对端编码**解码**出来的附加段（可能是加扰后的乱码，
            仅供日志展示）
        :param raw: 附加段的**原始字节**（1.7.5 起）；密码是逐字节 ``^0x7F``
            加扰的，只有拿原始字节才能还原明文（§2.86 ⑲）
        """
        peer = self.service.peers.get(ip)
        if peer is None:
            return
        tries = self._count_pwd_try(ip)
        if tries > share_proto.PWD_MAX_TRIES:
            # 原版在这里**只回一句错**，连比对都不做（反汇编 0x6FC4FB 分支），
            # 所以第 11 次即使密码正确也过不去 —— 用户得等窗口滑过去。
            self.callbacks.emit(
                "log",
                f"{ip} 10 分钟内第 {tries} 次要共享密码，超过 "
                f"{share_proto.PWD_MAX_TRIES} 次，回 Password try too much（原版口径）",
            )
            self.service.send_share_answer(
                peer,
                share_proto.encode_error(share_proto.ERR_PASSWORD_TOO_MUCH),
                public=False,
            )
            return
        expected = self.share_password()
        if self._password_matches(payload, expected, raw):
            self._share_ok[ip] = time.time()
            self._pwd_tries.pop(ip, None)   # 验证通过就清账，别让下一次被上次连累
            self.callbacks.emit("log", f"{ip} 的共享密码正确")
            entries = self.published_share_entries()
            self._note_served(ip, "", self._tagged(entries, ""))
            self._send_entries(peer, entries, public=False)
        else:
            # 诊断用：把**形状**记下来（字母数字打码，分隔符/空白保留）。
            # 原版交上来的就是一句 GBK 明文，形状应该全是 x；要不是，说明对端
            # 是第三方客户端，看这一行就能判断它把密码编成了什么花样。
            shape = "".join("x" if ch.isalnum() else ch for ch in str(payload or ""))
            self.callbacks.emit(
                "log",
                f"{ip} 的共享密码不正确（收到 {len(payload or '')} 字节，"
                f"{len(str(payload or '').split(chr(0)))} 段，形状 {shape!r}；"
                f"我设的密码 {len(expected)} 字符）",
            )
            self.service.send_share_answer(
                peer,
                share_proto.encode_error(share_proto.ERR_PASSWORD_WRONG),
                public=False,
            )

    @staticmethod
    def _is_nav_row(entry: dict) -> bool:
        """``.`` / ``..`` —— 目录清单里那两行导航（代表**这个目录本身**）。"""
        return str(entry.get("name") or "").strip() in (".", "..")

    def _share_entry_at(self, ip: str, index: int, hhmm: str) -> Optional[dict]:
        """按「序号 + HH:MM」在我**发给这个对端**的清单里找回那一项（§2.84/§2.140）。

        为什么不能只信序号：两次"要清单"之间共享目录可能变了（加/删了文件、
        改了名字），序号会整体错位，那时按序号取就会把**别的文件**发出去 ——
        这比"找不到"严重得多（等于把用户没打算共享的东西发给了对方）。
        所以规则是：**序号和时间都对得上就用；只对得上时间，用时间找；
        两者都对不上就认输**，绝不猜。

        ★★ 1.9.3（§2.140）两条改动：

        1. **逐层找**。原版可能同时握着根清单和某个子目录清单（"下载整个共享
           目录"和"下载子目录里的东西"两种请求交错），而两层的序号可能同为 0。
           只按最后一层解，会把请求解到错的层去。所以按``_served_layers``
           从最近一层往前找，先苛刻匹配（序号 + 时间），再退到"只按时间"。
        2. **``.`` / ``..`` 不再是死路**。用户实测：原版在子目录里点「下载」，
           发过来的就是 ``序号 0 / 22:20`` —— 那是 ``..`` 那一行，它要的是
           **整个目录**。1.9.1 加的那句"见到 ``..`` 就认输"直接把请求丢了，
           原版等不到文件邀约 ⇒ 界面"点下载没反应"。现在 ``..`` 条目自带
           ``path``（= 那个目录的绝对路径），照常返回，由
           :meth:`_on_share_download` 整包发过去。

           ⚠️ 但**只认序号 + 时间都对的**那一种命中：下面"只按时间找"的兜底
           仍然跳过导航行 —— 那是给"序号错位"用的，拿它去捞 ``..`` 只会撞上
           同一分钟的另一个文件。
        """
        layers = self._served_layer_lists(ip)
        # 1) 序号 + 时间都对得上（最可信）：从最近一层往前
        for entries in layers:
            if 0 <= index < len(entries):
                found = entries[index]
                if not hhmm or share_proto.hhmm_of(found) == hhmm:
                    return found
        # 2) 只对得上时间：只在普通条目上兜底，别拿时间捞导航行
        if hhmm:
            for entries in layers:
                for entry in entries:
                    if self._is_nav_row(entry):
                        continue
                    if share_proto.hhmm_of(entry) == hhmm:
                        return entry
        return None

    def _shared_path_of(self, entry: dict) -> Optional[str]:
        """条目 → 磁盘上的绝对路径；**必须是某个共享条目本身或它里面的东西**。

        条目自带 ``path`` 时（根清单和展开过子目录的条目都带）直接用 —— 但仍要
        过一遍 ``realpath`` 检查：共享的东西可能在中途被换成软链接，或者被删了。
        没带 ``path``（老格式/老客户端）就按名字在**共享条目**里找。

        ★ 1.6.6 起共享是一张**列表**（可以多个文件、多个目录），所以"在不在
        共享范围内"要对着每一个条目各比一次，不能只比一个根目录。
        """
        name = str(entry.get("name") or "")
        items = self.published_share_items()
        if not items or not name:
            return None
        candidate = str(entry.get("path") or "")
        if not candidate:
            for item in items:
                base = os.path.basename(os.path.normpath(item))
                if base.lower() == name.lower():
                    candidate = item
                    break
            if not candidate:
                return None
        try:
            real = os.path.realpath(candidate)
        except OSError:
            return None
        if not os.path.exists(real):
            return None
        for item in items:
            try:
                real_item = os.path.realpath(item)
            except OSError:
                continue
            if real == real_item or real.startswith(real_item + os.sep):
                return real
        return None

    def _on_share_download(self, ip: str, payload: str) -> None:
        """原版点了「下载」（``0x93``）—— 我们**主动把文件发过去**。

        IPMSG 的文件传输是 push 模型（§2.46）：没有"请给我字节"这种请求，
        只有 A 发邀约、B 反向连回来收。所以这里的正确动作是调 :meth:`send_files`，
        而不是回一个"同意下载"的应答 —— 原版那边没有等应答，它在等邀约。

        ★ 目录也给发：:meth:`send_files` 对目录只发**一条** ``FileType.DIR``
        附件条目，对端点接收后一次 TCP 把整棵树拉走（§2.46）。
        """
        index, hhmm = share_proto.parse_download_request(payload)
        if index < 0:
            self.callbacks.emit("log", f"{ip} 要下载共享文件，但载荷看不懂：{payload!r}")
            return
        if not self.published_share_items():
            self.callbacks.emit("log", f"{ip} 要下载共享文件，但共享没开")
            return
        if not self._share_unlocked(ip):
            self.callbacks.emit("log", f"{ip} 要下载共享文件，但没通过共享密码")
            self._tell_needs_password(ip)
            return
        entry = self._share_entry_at(ip, index, hhmm)
        if entry is None:
            self.callbacks.emit(
                "log",
                f"{ip} 要下载第 {index} 项（{hhmm or '无时间'}），"
                "但我这边找不到这一项（共享目录可能变了）",
            )
            return
        path = self._shared_path_of(entry)
        if path is None:
            self.callbacks.emit("log", f"{ip} 要的 {entry.get('name')} 已不在共享目录里")
            return
        # ★★ 1.9.3（§2.140）：``..`` / 目录条目 = "把整个目录给我"。
        #   原版在子目录里点「下载」发的是 ``序号 0 / 目录 mtime``，指的就是
        #   ``..`` 那一行；根清单里点共享目录那一条也是同一个意思。
        #   `send_files` 对目录只发一条 DIR 邀约，对端接了一次 TCP 拉走整棵树。
        is_dir = os.path.isdir(path)
        self.callbacks.emit(
            "log",
            f"{ip} 要下载共享{('目录 ' if is_dir else '文件 ')}"
            f"{entry.get('name')}，正在发给他",
        )
        self.send_files(ip, [path])
        # ★ 1.8.40：原版也可能走普通文件共享通道（0x93）来拿群共享里那个
        #   路径，按 realpath 命中就同样计一次，别让这条路漏掉。
        try:
            self._bump_group_share_downloads(path, ip)
        except Exception:                  # noqa: BLE001
            log.exception("文件共享下载次数累加失败")

    def _on_share_get_file(self, ip: str, payload: str) -> None:
        """原版在共享目录里点了某个**文件**的「下载」（``0x97``，§2.142）。

        ★★ 1.9.3：**这才是聊天窗那扇共享窗里「下载」的真身**。以前我们只认
        ``0x93``（``序号_HH:MM``），这条落进"暂未处理的命令"，日志里只留一条
        ``UNKNOWN_0x97`` —— 用户看到的就是"点了下载没反应"，而我们这边连一句
        "要下载"都不会打。

        载荷：``\\相对目录>序号<HH:MM<文件名``（实测
        ``\\soft>1<13:39<360FileSetup.exe``）。和 ``0x93`` 的区别是**带名字**，
        所以找回文件时以"目录 + 名字"为主，序号和时间只用来核对。

        安全口径不变：对端给的字符串一律当敌人看 —— 目录走
        :meth:`_resolve_share_subdir` 的逐段 realpath 闸，名字不许带分隔符，
        最后再用 :meth:`_shared_path_of` 复核"它确实在共享范围内"。
        """
        rel_dir, index, hhmm, name = share_proto.parse_get_file_request(payload)
        if index < 0 or not name:
            self.callbacks.emit("log", f"{ip} 要下载共享文件，但载荷看不懂：{payload!r}")
            return
        if not self.published_share_items():
            self.callbacks.emit("log", f"{ip} 要下载共享文件，但共享没开")
            return
        if not self._share_unlocked(ip):
            self.callbacks.emit("log", f"{ip} 要下载共享文件，但没通过共享密码")
            self._tell_needs_password(ip)
            return
        # 名字必须是**单个文件名**：带分隔符或 `.`/`..` 一律当越界，别拼路径
        if ("\\" in name or "/" in name or name in (".", "..")
                or name != name.strip()):
            self.callbacks.emit(
                "log", f"{ip} 要下载的文件名不合法（{name!r}），已忽略"
            )
            return

        # 先看我发出去的那一份清单里有没有同名条目 —— 有就用它自己的 path
        # （共享条目被改名/挪位置时，只有这份 path 是准的）
        found = self._share_entry_at(ip, index, hhmm)
        candidate = ""
        if found is not None and str(found.get("name") or "") == name:
            candidate = str(found.get("path") or "")

        if not candidate:
            if rel_dir:
                folder = self._resolve_share_subdir(rel_dir)
                if folder is None or not os.path.isdir(folder):
                    self.callbacks.emit(
                        "log",
                        f"{ip} 要下载 {rel_dir}\\{name}，但那个目录不在共享里",
                    )
                    return
                candidate = os.path.join(folder, name)
            else:
                # 共享根：按名字对共享条目的 basename（根清单就是这么发布的）
                for item in self.published_share_items():
                    base = os.path.basename(os.path.normpath(item))
                    if base.lower() == name.lower():
                        candidate = item
                        break
                if not candidate:
                    self.callbacks.emit(
                        "log", f"{ip} 要下载 {name}，但我这边找不到这一项"
                    )
                    return

        entry = {
            "name": name,
            "path": candidate,
            "dir": os.path.isdir(candidate),
        }
        resolved = self._shared_path_of(entry)
        if resolved is None:
            self.callbacks.emit(
                "log", f"{ip} 要的 {name} 不在共享范围里（或已被删掉）"
            )
            return
        is_dir = os.path.isdir(resolved)
        where = f"{rel_dir}\\" if rel_dir else ""
        self.callbacks.emit(
            "log",
            f"{ip} 要下载共享{('目录 ' if is_dir else '文件 ')}{where}{name}"
            f"（0x97，序号 {index} / {hhmm or '无时间'}），正在发给他",
        )
        self.send_files(ip, [resolved])
        try:
            self._bump_group_share_downloads(resolved, ip)
        except Exception:                  # noqa: BLE001
            log.exception("文件共享下载次数累加失败")

    def _on_share_open_dir(
        self, ip: str, payload: str, base: int = int(Command.SHARE_OPEN_DIR_REQ)
    ) -> None:
        """原版双击了一个目录行（``0x98`` / ``0x96``）—— 回该目录下一层的清单。

        路径是**对端给的字符串**（``\\soft`` / ``\\soft\\sub``），先剥分隔符、
        再走 :meth:`_resolve_share_subdir` 的逐段 realpath 闸；闸不过就当没这
        回事（不回、不报错给对端，只记日志）—— 这是个任意目录读取的入口，
        宁可不响应。

        路径为空（或只有 ``\\``）当作"要根清单"（也就是共享条目本身那几条）。

        ★★ 1.9.1（§2.136）：**应答命令号必须跟请求配对** —— ``0x96`` 用
        ``0x95`` 回、``0x98`` 用 ``0x99`` 回。原版界面双击时发的是 ``0x98``，
        我们以前只认 ``0x96``，那条请求落进"暂未处理的命令"，原版等应答超时
        ⇒ 界面一片空白（用户报的"点进去是空白"）。实测见
        :data:`linx.protocol.constants.Command.SHARE_OPEN_DIR_PUB_REQ`。
        """
        index, hhmm, raw_rel = share_proto.parse_open_dir_request(payload)
        if index < 0:
            self.callbacks.emit("log", f"{ip} 要打开共享子目录，但载荷看不懂：{payload!r}")
            return
        # ★★ 1.8.42（§2.131）：原版在**群共享窗**双击别人共享的目录时，
        #   带过来的可能不是目录名，而是 0x9B 里那个持久序号（或
        #   ``<gid8hex>\<序号>``）。两种写法都归一成目录名再走路径闸。
        #   这条日志是「原版点不进复刻版共享目录」的判读点：
        #   有它 = 原版确实发了进目录请求；没有 = 它走的是别的命令，别再猜路径。
        rel_path = self._normalize_open_dir_path(ip, raw_rel)
        answer_cmd = (
            Command.SHARE_OPEN_DIR_PUB_ANS
            if (int(base) & 0xFF) == int(Command.SHARE_OPEN_DIR_PUB_REQ)
            else Command.SHARE_PUB_ANS
        )
        self.callbacks.emit(
            "log",
            f"{ip} 要打开共享目录 0x{int(base) & 0xFF:02X}（回 0x{int(answer_cmd):02X}）："
            f"序号={index} 时:分={hhmm or '无'} "
            f"原文={raw_rel!r} 归一={rel_path!r}",
        )
        peer = self.service.peers.get(ip)
        if peer is None:
            return
        if not self.published_share_items():
            return
        if not self._share_unlocked(ip):
            self.callbacks.emit(
                "log", f"{ip} 要打开共享目录 {rel_path or '(根)'}，但没通过共享密码"
            )
            self._tell_needs_password(ip)
            return
        if (rel_path or "").strip("\\/"):
            folder = self._resolve_share_subdir(rel_path)
            if folder is None or not os.path.isdir(folder):
                self.callbacks.emit(
                    "log",
                    f"{ip} 要打开的 {rel_path} 不在共享里，已忽略"
                    "（若是群共享目录，本轮还没放行群路径，见 §2.136 四）",
                )
                return
            entries = share_io.list_entries(folder)
            # ★ 目录清单第一条是 ``..``（§2.136 实测原版就这么回）：
            #   序号沿用请求里那个序号、类型当目录、时间取该目录自己的
            #   mtime。对端靠它画"返回上一级"那一行；少给它就出不来了。
            #
            # ★★ 1.9.3（§2.140）：**必须带 path**（= 这个目录自己）。原版在
            #   子目录里点「下载」发过来的就是这一行（序号 0 + 目录 mtime），
            #   它要的是"把整个目录给我"。1.9.1 故意不带 path、还让
            #   `_share_entry_at` 见到 `..` 就认输 —— 两份保守叠起来的结果是
            #   原版点了下载什么也收不到（用户实测"没反应"）。
            try:
                dot_mtime = float(os.path.getmtime(folder))
            except OSError:
                dot_mtime = 0.0
            served: list[dict] = [{
                "name": "..",
                "dir": True,
                "size": 0,
                "mtime": dot_mtime,
                "index": int(index),
                "downloads": 0,
                "path": folder,
            }]
            served.extend(self._tagged(entries, folder))
        else:
            folder = ""
            served = self._tagged(self.published_share_entries(), folder)
        # 这一层那一份清单从 0 重新编号 —— 按**层**记下来（§2.140），
        # 等它的下载请求回来时按"序号 + 时间"逐层找回。
        self._note_served(ip, rel_path, served)
        # ★★ 1.9.2（§2.138）：**整层清单合并成一个报文**（条目之间 ``||``）。
        #   原版把每个 ``0x99`` 报文当成"这个目录的完整清单"，一条一个报文
        #   等于覆盖 N 次 —— 用户实测 159 项只显示出最后一项。
        self._send_entries(peer, served, commanded=int(answer_cmd))
        self.callbacks.emit(
            "log",
            f"{ip} 打开了共享目录 {rel_path or '(根)'}，"
            f"回给他 {len(served)} 项（0x{int(answer_cmd):02X}，合并报文）",
        )

    def _normalize_open_dir_path(self, ip: str, rel_path: str) -> str:
        """把进目录请求（``0x98`` / ``0x96``）带来的相对路径归一成「目录名[\\子目录…]」。

        原版文件共享窗发的是 ``\\soft\\sub``；群共享窗里条目的身份是
        ``0x9B`` 的**持久序号**（§2.117，``FeiqCfg.xml`` 里跳号是常态），
        所以也可能是 ``\\4`` 或 ``\\872271e5\\4``。纯数字段按"我发给这个
        IP 的那份清单"回查名字；查不到就原样留着，交给路径闸拒绝。
        """
        parts = [p for p in (rel_path or "").replace("/", "\\").split("\\") if p]
        if (len(parts) > 1 and len(parts[0]) == 8
                and all(c in "0123456789abcdefABCDEF" for c in parts[0])):
            parts = parts[1:]
        served = self._served_lists.get(ip) or self.published_share_entries()
        out: list[str] = []
        for seg in parts:
            if seg.isdigit():
                idx = int(seg)
                if 0 <= idx < len(served):
                    name = str(served[idx].get("name") or "").strip()
                    if name:
                        out.append(name)
                        continue
            out.append(seg)
        return "\\".join(out)

    def _resolve_share_subdir(self, rel_path: str) -> Optional[str]:
        """``soft`` / ``soft\\sub`` → 磁盘上的绝对路径；越界/不存在 → ``None``。

        ★ 第一段必须是**某个共享条目的名字**（对外发布时用的就是它）：
        ``soft`` → 那条共享目录本身、``soft\\sub`` → 它下面的 sub；
        命中的是**文件**条目就直接返回那个文件（没有下一层）。

        容错：只共享了一个条目时，``\\sub`` 这种"不带条目名"的写法也认
        （老客户端可能直接发子目录名）—— 两种写法都逐段落在一个 realpath
        校验里，越不出这个条目。
        """
        items = self.published_share_items()
        if not items:
            return None
        parts = [
            p for p in (rel_path or "").replace("/", "\\").split("\\") if p and p != "."
        ]
        if not parts:
            return None
        base: Optional[str] = None
        rest: list[str] = []
        for item in items:
            name = os.path.basename(os.path.normpath(item))
            if name.lower() == parts[0].lower():
                base, rest = item, parts[1:]
                break
        if base is None:
            if len(items) == 1:
                base, rest = items[0], parts
            else:
                return None
        try:
            current = os.path.realpath(base)
            base_real = current
        except OSError:
            return None
        if not os.path.exists(current):
            return None
        for position, part in enumerate(rest):
            if part == "..":
                return None
            candidate = os.path.join(current, part)
            if not os.path.exists(candidate):
                return None
            real = os.path.realpath(candidate)
            if not real.startswith(base_real + os.sep):
                return None
            # 只有**最后一段**可以是文件（界面要定位"共享的那个文件"）；
            # 中间任何一段是文件都说明路径不合法
            if position < len(rest) - 1 and not os.path.isdir(real):
                return None
            current = real
        return current

    def _on_share_answer(self, ip: str, payload: str, base: int) -> None:
        """收到原版的列表应答（``0x91``/``0x95``，一条一个报文）。"""
        entries, code = share_proto.decode_answers(payload)
        if code:
            self.callbacks.emit("log", f"{ip} 的共享：{share_proto.error_message(code)}")
            self.callbacks.emit("share_error", ip, code)
            return
        if not entries:
            return
        for entry in entries:
            entry["source"] = share_io.SHARE_SRC_ORIG   # 来源标记：界面按它挑下载命令（0x93）
        self._merge_share_entries(ip, entries)
        self.callbacks.emit("log", f"{ip} 的共享目录里有 {len(entries)} 项（原版通道）")

    def _merge_share_entries(self, ip: str, entries: list) -> None:
        """按文件名归并（两条通道会重复报同一批文件）+ 发一次 ``share_list``。

        为什么必须去重：一次「刷新」我们同时发 ``0x7E`` + ``0x94`` + ``0x90``
        （1.6.8 起连"要密码那一路"也问），对端没有密码时**三条都会回同一批清单**；
        对端是本版还会再回两遍。直接 append 会让表里每条出现两三次。

        ★ 1.8.43（§2.131）：**丢掉 ``.`` / ``..`` 条目**。原版 ``0x95`` 会把
        目录里的 ``..`` 当成普通条目回一条（字段齐全：文件夹、该目录自己的
        修改时间、「来自于」）。以前照收，界面上就出现**两行两个点**：
        第 1 行是界面自己画的导航行（``..``），第 2 行是对端回的（``../``）
        —— 用户 2026-11-16 圈着截图说"去掉这两个点"。导航行只由界面画。
        顺手清掉 bucket 里**已经缓存**的这类条目（v143 跑起来后才修，内存里
        可能还留着一条）。
        """
        bucket = self._share_lists.setdefault(ip, [])
        if any(str(item.get("name") or "").strip() in (".", "..") for item in bucket):
            bucket[:] = [
                item for item in bucket
                if str(item.get("name") or "").strip() not in (".", "..")
            ]
        position = {
            str(item.get("name") or ""): index for index, item in enumerate(bucket)
        }
        for entry in entries:
            key = str(entry.get("name") or "")
            if key.strip() in (".", ".."):
                continue
            if key in position:
                bucket[position[key]] = entry
            else:
                position[key] = len(bucket)
                bucket.append(entry)
        self.callbacks.emit("share_list", ip, list(bucket))

    def _on_share_list_request(self, ip: str, path: str = "") -> None:
        """本版对端要清单（``0x7E``）。``path`` 非空 = 要那个目录的下一层。

        私有的 ``0x7E`` 原来不带参数（只能要根清单）。共享改成"清单、
        双击进去看"之后，进目录也需要一条请求 —— 直接给附加段加路径，
        老版本发空串，行为不变（等于要根清单）。

        ★ 1.6.7 起**也要密码**：以前私有通道完全不校验，只要知道 IP 就能把
        设了密码的共享列个精光（"密码"只挡原版通道，等于摆设）。现在未验证
        就回 JSON 错误包，对端走和原版一样的"弹密码框 → 0x92"流程。

        ★ 1.6.9：这里**只回「要密码」**，绝不再回「密码不对」。
        1.6.7/1.6.8 曾用 ``_share_bad`` 记"30 秒内输错过"，然后对私有通道回
        ``Password not correct``，想拦住"弹框→输错→再弹"的死循环 —— 但那把
        **上一次**的失败记到了**这一次**头上：用户取消后重新打开（或点刷新）
        还没输任何东西，界面就先蹦一句"共享密码不正确"，再输对的也会被这行
        旧消息盖住。这就是用户报的「输入了正确的密码还报密码不对」（§2.85 ⑬）。
        防死循环是**界面**的事（``_pwd_prompted`` + 显式按钮），不是协议的事。
        """
        peer = self.service.peers.get(ip)
        # 一项都没有 ⇒ 先回空的，别让人去输密码（和 ``_answer_share`` 同一个口径）
        if not self.published_share_items():
            self.service.send_share_list(peer, [])
            self.callbacks.emit("log", f"{ip} 要共享清单，但我这边一项都没有（回空清单）")
            return
        password = self.share_password()
        if password and not self._verify_share_password(ip):
            self.service.send_share_list_error(
                peer, share_proto.ERR_INPUT_PASSWORD
            )
            self.callbacks.emit(
                "log", f"{ip} 要共享清单，但我的共享设了密码（本版通道）"
            )
            return
        entries = self.published_share_entries() if not (path or "").strip() else self.share_children(path)
        self.service.send_share_list(peer, entries)
        self.callbacks.emit(
            "log",
            f"{ip} 要看共享文件{'（' + path + '）' if path else ''}，回给他 {len(entries)} 项",
        )

    def _on_share_list_error(self, ip: str, code: str) -> None:
        """本版通道的"要密码"（``0x7F`` 里带 JSON 错误包）。"""
        self.callbacks.emit("log", f"{ip} 的共享：{share_proto.error_message(code)}")
        self.callbacks.emit("share_error", ip, code)

    def _on_share_list(self, ip: str, entries: list) -> None:
        for entry in entries or []:
            entry["source"] = share_io.SHARE_SRC_OWN
        self._merge_share_entries(ip, entries or [])

    def _on_share_get(self, ip: str, name: str, rel_path: str = "") -> None:
        """对方要下载我共享目录里的文件（``0x7C``）。

        三条拒绝理由都只记日志、**不回任何错误报文**：
        我们没有"共享拒绝"这类命令，而且对方是局域网里的任意一台机器，
        给不给都得靠 ``share_enabled`` 这一个开关说话。

        ``rel_path`` 非空 = 对方是在**子目录里**点的下载。路径走和
        ``0x96`` 同一道逐段 ``realpath`` 闸，闸不过就当没这回事。
        """
        if not self.published_share_items():
            self.callbacks.emit("log", f"{ip} 想下载 {name}，但共享没开")
            return
        if not self._share_unlocked(ip):
            self.callbacks.emit("log", f"{ip} 想下载 {name}，但没通过共享密码")
            self._tell_needs_password(ip)
            return
        if (rel_path or "").strip():
            folder = self._resolve_share_subdir(rel_path)
            path = (
                share_io.resolve(folder, name)
                if folder and os.path.isdir(folder)
                else None
            )
        else:
            path = self._shared_path_of({"name": name})
        if path is None:
            self.callbacks.emit(
                "log", f"{ip} 要的 {rel_path + os.sep if rel_path else ''}{name} 不在共享目录里，已忽略"
            )
            return
        self.callbacks.emit("log", f"{ip} 正在下载共享文件 {name}")
        self.send_files(ip, [path])

    def send_files(
        self, peer_ip: str, paths: Iterable[str], text: str = "",
        *, multicast: bool = False,
    ) -> tuple[Message, list[TransferTask]]:
        """发送文件或文件夹。

        **目录只发一条附件条目**（``FileType.DIR``）：对端的待接收列表里只有
        目录名，点"接收"之后才在一次 TCP 连接里把整棵树的"清单流"拉走
        （格式见 :mod:`linx.protocol.dirpack`，原版就是这么做的）。

        这里曾经把目录 ``walk`` 成逐文件的扁平清单（名字带相对路径），
        好处是"不用实现目录递归"，代价是**对端看到的是一堆文件**、目录结构
        也只是文件名里的斜杠 —— 用户实测后明确要求"应该待接收的只有一个目录
        名字"（§2.46）。

        :return: (随附的文本消息, 建立的传输任务列表)
        """
        peer = self._resolve_peer(peer_ip)

        # 先把待发文件整理成清单（**不登记、不建任务**），
        # 这样"对方离线"时也能把文件名一并放进失败气泡里。
        plan: list[tuple[Attachment, str]] = []
        for raw in paths:
            path = os.path.abspath(raw)
            if os.path.isdir(path):
                plan.append(_describe_dir(path))
            else:
                plan.append((describe_local_path(path), path))

        if not plan:
            raise ValueError("没有可发送的文件")

        attachments = [att for att, _ in plan]

        # ★ 1.9.37（§2.187）：发给自己 —— 只留一条带附件的消息，不建传输任务
        #   （没有对端可传；附件里的 local_path 就是原文件，点开即可看）
        if self.is_self(peer_ip):
            return self._self_echo(
                peer_ip, text=text, kind=MessageKind.FILE, attachments=attachments
            ), []

        if not self.is_online(peer_ip):
            return self._offline_message(
                peer, text, kind=MessageKind.FILE, attachments=attachments
            ), []

        tasks: list[TransferTask] = []
        for att, local in plan:
            # 两侧都登记：协议服务负责应答协商，文件服务负责推数据
            self.service.register_outgoing_file(peer_ip, att, local)
            self.file_server.register(peer_ip, att, local)
            task = TransferTask(
                peer_ip=peer_ip,
                attachment=att,
                direction=Direction.OUT,
                state=TransferState.PENDING,
                local_path=local,
                file_id=att.file_id,
            )
            with self._tasks_lock:
                self._tasks[task.uid] = task
            tasks.append(task)

        msg = self.service.send_text(
            peer, text, attachments=attachments, multicast=multicast
        )
        self._record_outgoing(msg)
        self.callbacks.emit("log", f"准备发送 {len(attachments)} 个文件 → {peer_ip}")
        # 联调诊断：把**我们自己发出去的**附件条目原文再记一遍 —— 与对端的
        # "附件邀约原文"对照，就能判定差异出在进制、字段数还是属性位上（§2.46）。
        self.callbacks.emit(
            "log",
            "附件清单："
            + " | ".join(att.encode() for att in attachments[:6])[:400],
        )
        return msg, tasks

    def send_image(self, peer_ip: str, path: str) -> tuple[Message, list[TransferTask]]:
        """发送**内嵌图片**（截图 / 图片表情 / 转发的图）。

        **首选飞秋原生通道**：把图编码成 JPEG，按 512 字节切块走
        ``SENDIMAGE 0xC0``（见 :meth:`send_inline_image_bytes`）。这样真机飞秋
        与复刻版都能**直接在聊天框里把图画出来**（README §2.25）。

        编码不出 JPEG（没装 Qt、文件损坏等）时回退到老路子：走文件通道 +
        「单图片附件 + 无正文」的约定 —— 复刻版之间照样内嵌，真机飞秋则会在
        右侧弹文件接收。**回退是兜底，不是主路径**。

        返回 ``(消息, [])``：内嵌通道没有 TCP 传输任务，所以任务列表为空；
        回退时才会带上真正的 ``TransferTask``。
        """
        peer = self._resolve_peer(peer_ip)
        path = os.path.abspath(path)
        if not os.path.isfile(path):
            raise ValueError(f"找不到图片文件：{path}")
        if not is_image_name(os.path.basename(path)):
            raise ValueError(f"不是图片文件：{path}")

        # ★ 1.9.37（§2.187）：发给自己 —— 直接把本地文件当"已发送的图"挂上去
        if self.is_self(peer_ip):
            att = describe_local_path(path)
            att.local_path = path
            return self._self_echo(
                peer_ip, kind=MessageKind.IMAGE, attachments=[att]
            ), []

        if self.is_online(peer_ip):
            from .imaging import encode_jpeg, jpeg_name_for  # 惰性导入 Qt

            jpeg = encode_jpeg(path)
            if jpeg:
                msg = self.send_inline_image_bytes(
                    peer_ip, jpeg, name=jpeg_name_for(path), local_path=path
                )
                self.callbacks.emit(
                    "log",
                    f"发送图片 {os.path.basename(path)} → {peer_ip}"
                    f"（内嵌 JPEG，{len(jpeg)} 字节 / {(len(jpeg) + 511) // 512} 块）",
                )
                return msg, []
            self.callbacks.emit(
                "log", f"{os.path.basename(path)} 转不成 JPEG，退回文件通道发送"
            )
        return self._send_image_via_file(peer, peer_ip, path)

    def _send_image_via_file(
        self, peer: Peer, peer_ip: str, path: str
    ) -> tuple[Message, list[TransferTask]]:
        """老路子：走 TCP 文件通道，靠"单图片附件 + 无正文"表达"这是图"。

        和 :meth:`send_files` 的区别只有两点，但都关键：

          * 正文留空 —— 收端用"单图片附件 + 无正文"判定这是图而不是文件
            （见 :func:`linx.model.message.looks_like_inline_image`）；
          * 消息种类是 ``IMAGE`` —— 收端因此**不进接收队列**，直接自动接收，
            收完就在聊天框里显示出来（§2.14）。

        ⚠️ 对**真机飞秋**它只会显示「发送了 1 个文件，请在右侧接收」，不会内嵌。
        所以这条只当**兜底**用（转不出 JPEG、或者对端不是飞秋生态时）；
        正常情况下 :meth:`send_image` 走的是 :meth:`send_inline_image_bytes`
        的 0xC0 分块通道（README §2.25）。§2.24 当时以为这是唯一的路，
        是因为还不知道 0xC0 的载荷根本不是附件清单。
        """
        peer = self._resolve_peer(peer_ip)
        path = os.path.abspath(path)
        if not os.path.isfile(path):
            raise ValueError(f"找不到图片文件：{path}")
        if not is_image_name(os.path.basename(path)):
            raise ValueError(f"不是图片文件：{path}")

        # ⚠️ ``describe_local_path`` 返回**单个** ``Attachment``，不是二元组。
        # 这里曾经写成 ``att, _ = describe_local_path(path)``，于是**每一次**发图都
        # 抛 ``TypeError: cannot unpack non-iterable Attachment object`` ——
        # 截图发送、图片表情、命令行 ``image=`` 三条路一起坏掉。
        # 之所以 400+ 用例全绿还没发现：已有用例只覆盖了它**上面**那两个
        # ``raise ValueError``（路径不存在 / 不是图片），正常路径一次都没走过。
        att = describe_local_path(path)

        if not self.is_online(peer_ip):
            return self._offline_message(
                peer, "", kind=MessageKind.IMAGE, attachments=[att]
            ), []

        self.service.register_outgoing_file(peer_ip, att, path)
        self.file_server.register(peer_ip, att, path)
        task = TransferTask(
            peer_ip=peer_ip,
            attachment=att,
            direction=Direction.OUT,
            state=TransferState.PENDING,
            local_path=path,
            file_id=att.file_id,
        )
        with self._tasks_lock:
            self._tasks[task.uid] = task

        # ★ 命令号**保持 SENDMSG**，这条只走文件通道。
        # 别把 0xC0 塞进这条分支：`SENDIMAGE | FILEATTACHOPT` 配**附件清单**载荷
        # 会被飞秋整包丢弃（不给 RECVMSG、聊天窗一个字都没有）—— 因为 0xC0 的
        # 载荷根本不是附件清单，而是「10 字段头部 + `#\x00` + 512 字节 JPEG 分块」
        # （README §2.25，真机抓包定案）。当年四个变体全灭的结论只说明
        # "清单载荷走不通"，不说明命令号不对；现在 0xC0 由
        # :meth:`send_inline_image_bytes` 独占，别在这里复用。
        msg = self.service.send_text(
            peer, "", attachments=[att], kind=MessageKind.IMAGE,
        )
        # 自己发出的图本地路径就是刚截的那张，界面能立刻渲染出来
        att.local_path = path
        self._record_outgoing(msg, kind=MessageKind.IMAGE)
        self.callbacks.emit("log", f"发送图片 {os.path.basename(path)} → {peer_ip}")
        return msg, [task]

    def send_inline_image_bytes(
        self,
        peer_ip: str,
        data: bytes,
        *,
        name: str = "",
        local_path: Optional[str] = None,
    ) -> Message:
        """按**飞秋原生方式**发内嵌图片（``SENDIMAGE 0xC0`` 分块 JPEG）。

        与原版一模一样的载荷，所以真机飞秋和复刻版都能**直接在聊天框里画出来**
        （README §2.25）。``data`` 必须是 **JPEG 字节** —— 调用方负责转码；
        文件名只用于本地存档与气泡上的提示。

        与 :meth:`send_image` 的分工：``send_image`` 是**对外入口**（拿文件路径，
        自己转 JPEG 后优先调这里，转不出来才退回 TCP 文件通道）；这个方法收的
        已经是 JPEG 字节，给截图、图片表情、转发这类手里只有内存数据的场景用。
        """
        peer = self._resolve_peer(peer_ip)
        if not self.is_online(peer_ip):
            att = Attachment(file_id=0, name=name or "图片", size=len(data))
            return self._offline_message(
                peer, "", kind=MessageKind.IMAGE, attachments=[att]
            )
        msg = self.service.send_inline_image(
            peer, data, name=name, local_path=local_path
        )
        self._record_outgoing(msg, kind=MessageKind.IMAGE)
        return msg

    # ------------------------------------------------------------------
    # 出站：接收文件
    # ------------------------------------------------------------------

    def accept_files(
        self,
        peer_ip: str,
        attachments: Iterable[Attachment],
        *,
        packet_no: int = 0,
        save_dir: Optional[str] = None,
    ) -> list[TransferTask]:
        """接受文件邀约并发起下载。

        每个附件一条 TCP 连接（协议如此），但通过线程池限制并发数。
        """
        target_dir = save_dir or self.settings.download_dir
        os.makedirs(target_dir, exist_ok=True)

        tasks: list[TransferTask] = []
        for att in attachments:
            # 用 relative 版本：目录传输时名字里带子目录，不能压平
            full = unique_relative_path(target_dir, att.name)
            task = TransferTask(
                peer_ip=peer_ip,
                attachment=att,
                direction=Direction.IN,
                state=TransferState.PENDING,
                local_path=full,
                packet_no=packet_no,
                file_id=att.file_id,
            )
            task.transferred = self._resume_offset(task)
            with self._tasks_lock:
                self._tasks[task.uid] = task
            tasks.append(task)

            # 先礼貌地通知对方准备发（真正的数据靠随后的 TCP 连接）
            self.service.request_file(
                peer_ip, packet_no, att.file_id, is_dir=att.is_directory
            )
            self._pool.submit(self._download_worker, task)

        self.callbacks.emit("log", f"接受 {len(tasks)} 个文件 ← {peer_ip}")
        return tasks

    def _resume_offset(self, task: TransferTask) -> int:
        """这个任务能从多少字节处续传（0 = 从头传）。

        规则来自官网（文件断点续传页）:「**默认文件大于 1M 时才开启**，
        也可自定义设置」—— 所以小文件干脆不走续传（小文件的 ``.part``
        还没攒够就被传完了，为它维护断点纯属浪费）。

        续传的依据是**同名 ``.part`` 文件**：下载时先写 ``<目标>.part``，
        取消 / 失败时会保留它，所以下次收到同一个文件就知道"上次传到哪了"。

        两种情况**必须放弃续传、从头来**：
          * ``.part`` 比目标还大 —— 说明本地那个断点根本不属于这个文件；
          * ``.part`` 已经完整 —— 直接当 0，让接收端长度校验去兜底。
        """
        threshold = resume_min_bytes(self.settings)
        if task.attachment.is_directory:
            # 目录传的是"清单流"，续传没有语义（而且 .part 里是整条流的前缀，
            # 里面已经含着若干完整文件，从中间接上只会解包出垃圾）。
            return 0
        if threshold and task.total <= threshold:
            return 0
        part = f"{task.local_path}.part"
        try:
            done = os.path.getsize(part)
        except OSError:
            return 0
        if done <= 0 or (task.total and done >= task.total):
            return 0
        self.callbacks.emit(
            "log",
            f"从断点续传 {task.attachment.name}（已有 {done} / {task.total} 字节）",
        )
        return done

    def _download_worker(self, task: TransferTask) -> None:
        task.state = TransferState.ACTIVE
        self.callbacks.emit("transfer", task)
        # 关键：连的是**发送方**的 TCP 端口，不是自己的
        self.file_receiver.download(
            task.peer_ip,
            task.attachment,
            task.local_path,
            peer_port=self.service.peer_port(task.peer_ip),
            offset=task.transferred,
            # 连接建立后必须先发这条请求报文，否则对端的发送侧会一直
            # 阻塞在 recv 上（详见 LinxService.build_tcp_file_request）
            request_wire=self.service.build_tcp_file_request(
                task.peer_ip,
                task.packet_no,
                task.file_id,
                offset=task.transferred,
                is_dir=task.attachment.is_directory,
            ),
            is_dir=task.attachment.is_directory,
        )

    def reject_files(self, peer_ip: str, attachments: Iterable[Attachment], packet_no: int = 0) -> None:
        """拒绝文件邀约，并通知对方释放资源。"""
        for att in attachments:
            self.service.release_files(peer_ip, packet_no, att.file_id)
        self.callbacks.emit("log", f"已拒绝来自 {peer_ip} 的文件")

    def cancel_transfer(self, uid: str) -> None:
        """取消一个传输任务。"""
        with self._tasks_lock:
            task = self._tasks.get(uid)
        if task is None:
            return
        if task.direction == Direction.IN:
            self.file_receiver.cancel(uid)
        else:
            self.service.release_files(task.peer_ip, task.packet_no, task.file_id)
            self.file_server.release(task.peer_ip, task.file_id)
        task.state = TransferState.CANCELLED
        self.callbacks.emit("transfer", task)

    def resend_files(self, uid: str) -> None:
        """重发一个已完成的发送任务（飞秋传输面板的"重发"）。"""
        with self._tasks_lock:
            old = self._tasks.get(uid)
        if old is None or old.direction != Direction.OUT:
            return
        if not os.path.exists(old.local_path):
            self.callbacks.emit("log", f"重发失败：源文件已不存在 {old.local_path}")
            return
        self.send_files(old.peer_ip, [old.local_path])

    def remove_task(self, uid: str) -> None:
        """从任务列表里移除一条记录（只影响视图，不动磁盘文件）。"""
        with self._tasks_lock:
            self._tasks.pop(uid, None)

    def clear_finished_tasks(self) -> int:
        """清掉所有已结束的任务记录，返回清理条数。"""
        done = {
            TransferState.DONE,
            TransferState.CANCELLED,
            TransferState.FAILED,
        }
        with self._tasks_lock:
            stale = [uid for uid, t in self._tasks.items() if t.state in done]
            for uid in stale:
                self._tasks.pop(uid, None)
        return len(stale)

    # ---- 限速（原版「文件传送监视」窗里的「限速值 / 应用限速值」）----

    @property
    def send_speed_limit(self) -> int:
        return int(self.file_server.rate_limit)

    def set_send_speed_limit(self, limit: int, persist: bool = True) -> int:
        """设置发送限速值，返回真正生效的值。

        :param persist: 是否写进配置（"应用限速值"按下去就该记住，所以默认写）。
        """
        try:
            value = max(0, min(LIMIT_RANGE, int(limit)))
        except (TypeError, ValueError):
            value = 0
        self.file_server.set_rate_limit(value)
        if persist:
            self.settings.send_speed_limit = value
        if value:
            self.callbacks.emit(
                "log", f"发送限速已设为 {value}（0-10000，值越大越慢）"
            )
        else:
            self.callbacks.emit("log", "已取消发送限速")
        return value

    # ------------------------------------------------------------------
    # 内部：事件处理
    # ------------------------------------------------------------------

    def _on_peer_online(self, peer: Peer) -> None:
        self._remember(peer)
        self.callbacks.emit("peer_online", peer)

    def _on_peer_offline(self, peer: Peer) -> None:
        self._remember(peer)
        self.callbacks.emit("peer_offline", peer)

    def _on_peer_updated(self, peer: Peer) -> None:
        self._remember(peer)
        self.callbacks.emit("peer_updated", peer)

    def _remember(self, peer: Peer) -> None:
        """把对端写入历史联系人表。"""
        with self._contacts_lock:
            self._known_contacts[peer.ip] = peer
        try:
            self.history.save_peer(peer)
        except Exception:  # noqa: BLE001
            log.exception("保存联系人失败")

    def _on_message(self, msg: Message) -> None:
        conv = self.conversation(msg.peer_ip)
        # 回执 / 超时导致的"状态变化"不要重复入队：
        # 自己发出的消息，若状态已经不是 SENT（=已有确定结果），
        # 说明它是同一对象的状态刷新，就地更新即可。
        if msg.direction == Direction.OUT and msg.state != MessageState.SENT:
            for old in reversed(conv.messages):
                if old.uid == msg.uid:
                    old.state = msg.state
                    old.error = msg.error
                    break
            else:
                conv.messages.append(msg)
        else:
            conv.append(msg)

        if msg.direction == Direction.IN and msg.kind == MessageKind.IMAGE:
            self._image_msgs[(msg.peer_ip, msg.packet_no)] = msg

        if self.settings.save_history and msg.kind != MessageKind.SYSTEM:
            try:
                self.history.add_message(msg)
            except Exception:  # noqa: BLE001
                log.exception("写入聊天记录失败")

        self.callbacks.emit("message", msg)

    def _on_message_read(self, ip: str, packet_no: int) -> None:
        with self._conversations_lock:
            conv = self._conversations.get(ip)
        if conv is None:
            return
        for m in conv.messages:
            if m.packet_no == packet_no and m.direction == Direction.OUT:
                m.state = MessageState.READ
                self.callbacks.emit("message", m)

    def _record_outgoing(self, msg: Message, kind: Optional[MessageKind] = None) -> None:
        if kind is not None:
            msg.kind = kind
        self._on_message(msg)

    # ------------------------------------------------------------------
    # 待决策的文件邀约（§2.141）
    # ------------------------------------------------------------------
    #
    # 为什么放在引擎里而不是聊天窗里：邀约是"**对端在等我们回话**"的状态，
    # 不是界面的临时数据。以前它只挂在 ``TransferPanel.offers``（控件内存）上，
    # 而聊天窗默认 ``release_resource_after_close=True``（关窗即 deleteLater）
    # ⇒ 用户关一下聊天窗、再打开，"待接收的文件"整列空了 —— 对端还在那边等，
    # 我们这边连"有东西没处理"都不知道了。

    def note_pending_offer(self, offer: PendingOffer) -> PendingOffer:
        """登记一条待决策的邀约，返回**登记表里那一个对象**。

        同一个 ``(ip, 报文号)`` 重复到达时（原版重发、我们回完 ``RECVMSG``
        它又发一遍）必须**复用已有对象**：换一个新对象会让"界面上已经显示
        的那条"和"引擎里这条"变成两份，用户点了接收只摘掉其中一份，另一份
        在重开窗口时又冒出来。
        """
        key = (str(offer.peer_ip), int(offer.packet_no))
        with self._pending_lock:
            exists = self._pending_offers.get(key)
            if exists is not None:
                return exists
            self._pending_offers[key] = offer
        return offer

    def pending_offers(self, ip: Optional[str] = None) -> list[PendingOffer]:
        """还没处理完的邀约（``ip`` 给了就只取那个对端的）。

        顺手清掉附件已被摘空的（用户在这期间点了接收/拒收）—— 这样调用方
        拿到的永远只有"确实还没决定"的那几条。
        """
        with self._pending_lock:
            self._pending_offers = {
                key: offer
                for key, offer in self._pending_offers.items()
                if offer.attachments
            }
            items = list(self._pending_offers.values())
        if ip is not None:
            items = [offer for offer in items if offer.peer_ip == ip]
        return items

    def pending_offer(self, ip: str, packet_no: int) -> Optional[PendingOffer]:
        """按 ``(对端, 报文号)`` 取已登记的那条邀约（没有就 ``None``）。"""
        with self._pending_lock:
            return self._pending_offers.get((str(ip), int(packet_no)))

    def forget_pending_offer(self, ip: str, packet_no: int) -> None:
        """这条邀约处理完了（全收 / 全拒）—— 从登记表里摘掉。"""
        with self._pending_lock:
            self._pending_offers.pop((str(ip), int(packet_no)), None)

    def _on_file_offer(self, ip: str, attachments: list[Attachment], packet_no: int) -> None:
        self.callbacks.emit("log", f"{ip} 发来 {len(attachments)} 个文件的邀约")
        # ★ 共享里点的「下载」**也走这条路**：对方发来的是普通文件邀约，一样
        # 摆进右侧接收区，由用户自己选接收 / 另存 / 拒收（用户点名要求，1.6.4）。
        # 这里只把"这是你刚点的那一项"写进日志，方便排查 —— 绝不替他点接收。
        if self._take_share_pending(ip, attachments):
            self.callbacks.emit("log", f"{ip} 发来的是你刚在共享里点的那一项")
        if self.settings.auto_accept_files:
            self.accept_files(ip, attachments, packet_no=packet_no)
            return
        # ★ 先登记再通知界面：界面（聊天窗）随时可能被关掉重建，重建时按这份
        #   登记把"待接收"还原出来（§2.141）。
        offer = self.note_pending_offer(PendingOffer(
            peer_ip=ip,
            attachments=list(attachments),
            packet_no=int(packet_no),
        ))
        self.callbacks.emit("file_offer", ip, list(offer.attachments), packet_no)

    def _take_share_pending(self, ip: str, attachments: list[Attachment]) -> bool:
        """这批附件是不是"我刚从共享列表里点的那一个"？是就消掉标记。

        5 分钟过期：对方可能根本没开共享（原版飞秋就是这样），请求永远等不来
        邀约。标记一直留着的话，半小时后对方随手发个同名文件，我们会
        "莫名其妙自动收下" —— 这种"替你点了接收"的行为比多一步更糟。
        """
        now = time.time()
        for key, stamp in list(self._share_pending.items()):
            if now - stamp > 300:
                self._share_pending.pop(key, None)
        hits = [
            (ip, a.name) for a in attachments if (ip, a.name) in self._share_pending
        ]
        for key in hits:
            self._share_pending.pop(key, None)
        return bool(hits)

    def _on_inline_image(self, ip: str, attachments: list[Attachment], packet_no: int) -> None:
        """内嵌图片（截图）：**不进接收队列，直接收下**。

        用户要的是"接收端要能从聊天框直接看到图片"，图要是也得先去右上
        「要接收的文件」点一下才看得到，那和普通文件就没区别了。
        所以这里绕过邀约队列，立即建下载任务；下载完由
        :meth:`_on_receive_done` 把本地路径回填到那条消息上再广播一次，
        界面就把图渲染出来。
        """
        self.callbacks.emit("log", f"{ip} 发来一张图片，自动接收")
        image_dir = self._image_dir()
        try:
            os.makedirs(image_dir, exist_ok=True)
            self.accept_files(
                ip, attachments, packet_no=packet_no, save_dir=image_dir
            )
        except Exception as exc:  # noqa: BLE001 - 收图失败不该影响别的消息
            self.callbacks.emit("log", f"自动接收图片失败：{exc}")

    def _on_inline_image_data(
        self,
        ip: str,
        data: bytes,
        transfer_id: str,
        slot: Optional[Message] = None,
    ) -> None:
        """飞秋私有分块图片（``SENDIMAGE 0xC0``）收齐了：落盘 + 挂到那条消息上。

        与 :meth:`_on_inline_image` 的区别：那条走 TCP 文件通道（有附件、有进度），
        这条是**纯 UDP 分块**，收齐就是整张图的字节，没有任何下载任务。

        ``slot`` 是原版先发的那条占位消息（正文里带 ``/~#><传输号><B~``）。
        **必须往它上面挂图**，不能另起一条 —— 否则聊天窗会多出一个空消息。
        若对端没发占位消息（例如老版本），才退化成新建一条 IMAGE 消息。
        """
        from ..protocol.inline_image import save_image_ex  # 局部导入，避免循环依赖

        image_dir = self._image_dir()
        try:
            path, note = save_image_ex(data, image_dir, name_hint=f"linx-{transfer_id}")
        except OSError as exc:
            # ★ 1.9.6（§2.146）：**落盘失败不该等于图看不见**。图整块已经在内存里，
            #   退回系统临时目录再写一次 —— 用户要的结果是"聊天框里能看到这张图"，
            #   存在哪儿是次要的。以前这里直接 return，日志只有一句
            #   "保存内嵌图片失败：拒绝访问"，界面上什么都不出，看起来跟没收到一样
            #   （用户报障："能收到消息，但图片不显示"）。
            self.callbacks.emit("log", f"保存内嵌图片失败：{exc}（改存临时目录重试）")
            try:
                scratch = tempfile.mkdtemp(prefix="linx-img-")
                path, note = save_image_ex(
                    data, scratch, name_hint=f"linx-{transfer_id}"
                )
            except OSError as exc2:
                self.callbacks.emit("log", f"内嵌图片仍无法保存：{exc2}")
                return
        att = Attachment(
            file_id=0,
            name=os.path.basename(path),
            size=os.path.getsize(path),
            local_path=path,
        )
        # ``note`` 非空 = 收到的是飞秋自家的 ``LZW!`` 压缩图，落盘前已转 BMP。
        # 这条必须记：以前这种图存成 .img 后 QImage 认不出格式、界面静默
        # 不出图，日志里却只有一句"已收齐"（§2.41 用户报障）。
        self.callbacks.emit(
            "log",
            f"已保存内嵌图片 → {path}" + (f"（{note}）" if note else ""),
        )

        # ★ 1.9.17（§2.157）：分块可能比群通道占位先到，也可能调用方
        #   （老代码 / 探针）没传槽位。再查一次群占位表，别动不动就
        #   新建一条**单聊**消息 —— 那正是用户说的「同时还收到了单聊信息」。
        if slot is None:
            slot = self.service.lookup_image_slot(ip, transfer_id)
        if slot is not None:
            slot.attachments = [att]
            slot.kind = MessageKind.IMAGE
            # ★ 1.9.18（§2.158）：**必须回写历史**。占位消息入库时还没有图，
            #   只 emit 的话内存里能看到、``linx.db`` 里仍是空附件 —— 关掉群窗
            #   再打开又只剩一个时间戳（和 ``_on_receive_done`` 同一个坑）。
            if self.settings.save_history:
                try:
                    self.history.add_message(slot)
                except Exception:  # noqa: BLE001 - 写库失败不能吞掉这张图
                    log.exception("回写群图片附件失败")
            self.callbacks.emit(
                "log", f"内嵌图片已挂到消息（传输号 {transfer_id}，{slot.peer_ip}）"
            )
            # 只广播、不重新 ``_on_message``：这条消息已经在会话里了，
            # 再走一次会被当新消息追加（同 ``_on_receive_done`` 的处理）。
            # ★ 1.9.22（§2.163）：这是**同一条 IN 消息的重放**。
            #   ``LinxApp._emit_message`` 会按 uid 认出来并改投
            #   ``messageUpdated`` —— 主窗不再多弹一条 ``[文件]`` 通知，
            #   群聊窗则走 ``update_message`` 把图片块补到原来那条上。
            self.callbacks.emit("message", slot)
            return

        # ★ 这里曾经写成 ``self.peers.get(ip)`` —— LinxEngine 上根本没有
        #   ``peers`` 这个属性（对端表在 ``self.service.peers`` 里，外面要走
        #   ``get_peer()``）。于是"没有占位消息的小图"这条路一进来就
        #   AttributeError，被 service 的兜底 except 吞成一行"处理报文失败"，
        #   图片直接消失（用户实测：412 字节 / 344 字节的两张小图全军覆没）。
        peer = self.get_peer(ip)
        msg = Message(
            peer_ip=ip,
            peer_name=peer.name if peer else "",
            peer_host=peer.host if peer else "",
            text="",
            direction=Direction.IN,
            kind=MessageKind.IMAGE,
            state=MessageState.ACKED,
            attachments=[att],
        )
        self._on_message(msg)

    def expire_incomplete_images(self, idle: float = 20.0) -> int:
        """把「收不全」的图片收尾成一条**用户看得见的提示**（§2.165）。

        背景：一张图丢了一块就永远凑不满，以前界面上只留下一条**空白消息**
        （连时间戳以外什么都没有），用户完全没有线索；日志里也只有一句
        "开始接收内嵌图片"。真机上 64 条图片消息里有 25 条就是这么空着的。

        这里不伪造图、也不删占位消息 —— 只发一条 ``kind=SYSTEM`` 的本地提示，
        如实说明收到几块、缺几块、请对方重发。补发迟到时图仍会正常显示。

        :return: 本轮报告了几张（0 表示都正常）。
        """
        try:
            stalled = self.service.take_stalled_images(idle)
        except Exception:  # noqa: BLE001 - 诊断功能不许影响收图主流程
            log.exception("检查未收齐的图片失败")
            return 0
        for ip, tid, prog, slot in stalled:
            target = slot.peer_ip if slot is not None else ip
            text = (
                f"图片接收不完整：收到 {prog.blocks}/{prog.chunk_total} 块"
                f"（缺 {prog.missing_blocks} 块，共 {prog.total} 字节）。"
                "对方可能还在重试；若一直不完整，请让对方重发这张图，"
                "或改用「发送文件」方式发送。"
            )
            peer = slot.peer_name if slot is not None else ""
            note = Message(
                peer_ip=target,
                peer_name=peer or getattr(self.get_peer(ip), "name", "") or "",
                text=text,
                direction=Direction.IN,
                kind=MessageKind.SYSTEM,
                state=MessageState.ACKED,
                timestamp=time.time(),
            )
            self.callbacks.emit("message", note)
            # 落一条 SYSTEM 记录：**必须留痕**。否则关掉聊天窗再打开，那条消息
            # 又变回一个没有解释的空白气泡（提示只在当时那个窗口里活着）。
            # 与 ``ChatWindow._remember_note`` 同一条路子：kind=SYSTEM 的本地提示
            # 也进历史，重开时由 ``MessageView._note_blocks`` 还原成 ⓘ 行。
            settings = getattr(self, "settings", None)
            history = getattr(self, "history", None)
            if (
                history is not None
                and settings is not None
                and getattr(settings, "save_history", False)
            ):
                try:
                    history.add_message(note)
                except Exception:  # noqa: BLE001 - 记提示失败不该影响已显示的提示
                    log.exception("保存图片收不全提示失败")
            self.callbacks.emit(
                "log",
                f"{ip} 的图片收不全（传输号 {tid}）：缺 {prog.missing_blocks} 块 / "
                f"缺口 {prog.describe_gaps()}",
            )
        return len(stalled)

    def _on_transfer_request(self, ip: str, packet_no: int, file_id: int, kind: str) -> None:
        """对方请求我们发送某个文件 -> 排入发送队列。"""
        if not self.file_server.enqueue_request(ip, file_id):
            self.callbacks.emit("log", f"{ip} 请求了未登记的文件号 {file_id:#x}")

    def _reconcile_task(self, incoming: TransferTask) -> TransferTask:
        """把文件服务新建的任务**归并**回 send_files / accept_files 预建的那条上。

        ``send_files`` / ``accept_files`` 都会先登记一条 ``PENDING`` 任务
        （uid A，界面上显示"排队中"），而 ``FileServer`` / ``FileReceiver``
        在 TCP 数据真正流动时又会**另建**一条新任务（uid B）—— 进度全记在
        B 上，A 永远停在"排队中"；监视窗里就出现"一条排队中不动 + 传完
        才多出一条已完成"的鬼影（§2.29 用户实测）。

        这里按 ``(对端, 方向, 文件号)`` 找到**未终态**（PENDING/ACTIVE）的
        预建任务，把 B 的动态字段搬回 A 并返回 A —— **uid 全程稳定**，
        所有按 uid 索引的视图（聊天窗右栏 / 监视窗 / 传输记录持久化）
        都原地更新。找不到就原样登记返回。

        ⚠️ 匹配条件必须是 PENDING **或 ACTIVE**，不能只看 PENDING：
        FileServer/FileReceiver 对一次传输全程用**同一个任务对象**回调
        ``on_progress``（ACTIVE）→ ``on_done``（DONE）。若只匹配 PENDING，
        on_progress 已把 A 推进到 ACTIVE，随后 on_done 就找不到可归并的
        任务，B 又被登记进来 —— 鬼影换了个时序复活（§2.30 收尾时发现）。
        终态（DONE/FAILED/CANCELLED）不参与匹配：file_id 每次发送递增分配，
        同键终态任务 = 历史记录，不该被后来的传输误归并。
        """
        if incoming.state == TransferState.PENDING:
            return incoming
        with self._tasks_lock:
            existing: Optional[TransferTask] = None
            for task in self._tasks.values():
                if (
                    task is not incoming
                    and task.peer_ip == incoming.peer_ip
                    and task.direction == incoming.direction
                    and task.file_id == incoming.file_id
                    and task.state in (TransferState.PENDING, TransferState.ACTIVE)
                ):
                    # dict 保序：同键有多条时取**最后登记**的那条
                    existing = task
            if existing is None:
                self._tasks[incoming.uid] = incoming
                return incoming
            existing.state = incoming.state
            existing.transferred = incoming.transferred
            if incoming.started_at:
                existing.started_at = incoming.started_at
            existing.finished_at = incoming.finished_at
            existing.error = incoming.error
            if incoming.local_path:
                existing.local_path = incoming.local_path
            return existing

    def _on_send_done(self, task: TransferTask) -> None:
        task = self._reconcile_task(task)
        with self._tasks_lock:
            self._tasks[task.uid] = task
        self._persist_transfer(task)
        self.callbacks.emit("transfer", task)
        self.callbacks.emit("log", f"已发送 {task.attachment.name} → {task.peer_ip}")

    def _on_receive_done(self, task: TransferTask) -> None:
        task = self._reconcile_task(task)
        with self._tasks_lock:
            self._tasks[task.uid] = task
        self._persist_transfer(task)
        self.callbacks.emit("transfer", task)
        self.callbacks.emit(
            "log", f"已接收 {task.attachment.name} → {task.local_path}"
        )

        # 内嵌图片收完了：把路径回填到那条消息上再广播一次，
        # 聊天窗收到 messageUpdated 就会把图渲染出来（§2.14）。
        # ★ 1.9.22（§2.163）：这里同样是「同 uid 重放」，由
        #   ``LinxApp._emit_message`` 改投 messageUpdated，主窗不会重复通知。
        msg = self._image_msgs.pop((task.peer_ip, task.packet_no), None)
        if msg is not None and task.local_path:
            for att in msg.attachments:
                if att.file_id == task.file_id:
                    att.local_path = task.local_path
            # ★ 把刚回填的路径**写回历史**：这条消息入库时图还没下载完，
            #   库里那份是没有 local_path 的。不覆盖的话，关掉聊天窗再打开
            #   就得靠 `_backfill_image_path` 猜（收到的图落盘还改了名，
            #   猜不中就是一片空白）。
            if self.settings.save_history:
                try:
                    self.history.add_message(msg)
                except Exception:  # noqa: BLE001
                    log.exception("回写图片路径失败")
            # 只广播，不重新 ``_on_message``：那条消息已经在会话里了，
            # 再走一次会被当新消息再追加一条（Conversation.append 不去重）。
            # 聊天窗的 ``append_message`` 见 uid 已存在会自动转成 update，
            # 于是把"图片"那块补进去。
            self.callbacks.emit("message", msg)
        if self.settings.open_folder_after_receive and task.local_path:
            _reveal_in_file_manager(task.local_path)

    def _on_transfer_error(self, task: TransferTask, error: str) -> None:
        task = self._reconcile_task(task)
        with self._tasks_lock:
            self._tasks[task.uid] = task
        self._persist_transfer(task)
        self.callbacks.emit("transfer", task)
        self.callbacks.emit("log", f"传输失败 {task.attachment.name}：{error}")

    def _persist_transfer(self, task: TransferTask) -> None:
        try:
            self.history.save_transfer(
                task.uid,
                task.peer_ip,
                task.attachment,
                task.direction,
                task.state.value,
                task.local_path,
                task.transferred,
            )
        except Exception:  # noqa: BLE001
            log.exception("保存传输记录失败")

    # ------------------------------------------------------------------
    # 备份
    # ------------------------------------------------------------------

    def backup_data(self, target_path: str) -> None:
        """备份聊天记录/联系人到指定文件（飞秋"备份数据"）。"""
        self.history.backup_to(target_path)

    def restore_data(self, source_path: str) -> None:
        self.history.restore_from(source_path)

    def stats(self) -> dict[str, int]:
        return self.history.stats()


# --------------------------------------------------------------------------
# 辅助
# --------------------------------------------------------------------------


def _password_hit(text: str, expected: str) -> bool:
    """在一段（已经解出来的）密码文本里判"是不是这个密码"（§2.84）。

    两级口径：

    1. **第一段整段相等**——原版的口径。反汇编里它把附加段当 C 字符串
       （``MultiByteToWideChar(..., -1, ...)``）交给 ``wcscmp``，``\\0`` 之后
       的内容它根本看不到；而且**不裁剪**，空格就是密码的一部分
       （1.7.3 以前这里 ``strip()`` 过，两个空格的密码被裁成空串直接判死）。
    2. **任意一段、剥掉引号/空白/分隔符后相等**——给第三方客户端兜底。
       实测有客户端正文空着、把密码放在第二段。
    """
    pieces = text.split("\x00")
    if pieces and pieces[0] == expected:
        return True
    want = expected.strip()
    if not want:
        return False
    for piece in pieces:
        text_piece = piece.strip().strip("\"'").strip().strip(":/").strip()
        if text_piece and text_piece == want:
            return True
    return False


def _describe_dir(root: str) -> tuple[Attachment, str]:
    """把一个文件夹描述成**一条** ``FileType.DIR`` 附件。

    大小按原版的做法写成"文件内容之和"（不含清单流的头部）—— 实测原版
    发 ``report`` 时声明 130887983，实际推了 130893077 字节。接收端因此
    **不能**拿这个数做长度校验，只能读到流尾（见 ``FileReceiver.download``）。
    """
    att = describe_local_path(root)
    try:
        entries = dirpack.scan_dir(root)
        att.size = dirpack.declared_size(entries)
    except OSError:
        att.size = 0
    return att, root


def _reveal_in_file_manager(path: str) -> None:
    """在系统文件管理器中定位文件。失败时静默忽略。"""
    import subprocess
    import sys

    try:
        if sys.platform.startswith("win"):
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", path])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(path)])
    except Exception:  # noqa: BLE001
        log.debug("无法打开文件管理器", exc_info=True)
