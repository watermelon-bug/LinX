"""协议服务层：命令路由、对端状态维护、消息收发。

这一层把 UDP 报文与上层业务（UI / 存储）解耦：
  - 上行：``UdpTransport`` 收到字节 -> 解析 -> 分发到具体命令处理器
  - 下行：上层调用 ``send_text`` / ``send_files`` 等方法 -> 组包 -> 发送

与飞秋的互操作要点（[OBS]）：
  1. 用户名/主机名中的冒号必须替换，否则报文结构会被破坏。
  2. ``BR_ENTRY`` 广播后必须用 ``ANSENTRY`` 应答，对方才会把你加进列表。
  3. 带 ``SENDCHECKOPT`` 的消息必须回 ``RECVMSG``，否则飞秋会反复提示失败。
  4. 飞秋在附加段尾部追加扩展信息（个性签名等），解析时必须容忍多余分段。
"""

from __future__ import annotations

import logging
import os
import sys
import socket
import threading
import time
from typing import Callable, Iterable, Optional

from ..model.message import (
    Direction,
    Message,
    MessageKind,
    MessageState,
    looks_like_inline_image,
)
from ..model.peer import Peer
from ..protocol import packet as pkt
from ..protocol import richtext as rt
from ..protocol import group_message as gmsg
from ..protocol import group_invite as ginv
from ..model import share as share_io
from ..model import share_proto
from ..model import groups
from ..protocol.attachment import Attachment, decode_attachments, encode_attachments
from ..protocol.inline_image import (
    CHUNK_SIZE as CHUNK_BYTES,
    GROUP_IMAGE_FLAG,
    GROUP_IMAGE_PACE,
    GROUP_IMAGE_REPEAT,
    REPEAT as IMAGE_REPEAT,
    ImageAssembler,
    ImageHeader,
    guess_mime,
    make_ack,
    make_marker,
    split_group_image,
    split_image,
    split_marker,
)
from ..protocol.constants import (
    DEFAULT_ENCODING,
    LEGACY_ENCODING,
    PROTOCOL_VERSION,
    UTF8_OPTIONS,
    Command,
    Option,
    decode_command,
    encode_command,
    feiq_version_string,
    parse_feiq_version,
)
from .transport import UdpTransport, group_identity_mac, primary_mac

try:  # 版本字符串可能因包名冲突取不到，退回硬编码
    from .. import CLIENT_VERSION as _CLIENT_VERSION
except Exception:  # pragma: no cover
    _CLIENT_VERSION = "LinX"


#: 收图回执策略（§2.165）。
#:
#: * ``"each"``（默认）—— 每块都回 ``0xC1``，与**原版自己作为接收方**的行为一致；
#: * ``"done"`` —— 整张图收齐才回一次（1.9.24 试过，**已证明无效**，见下）。
#:
#: 1.9.24 曾改成 ``done``，依据是"逐块回执让发送端认为已完成、于是不补发丢失块"。
#: 2026-11-22 18:47 真机把它否掉了：不回执时原版那张 137 块的图**每块仍然只发一遍**
#: （日志「重复 0 次」），然后再无任何补发，缺的 19 块永远补不上。也就是说
#: **这个版本的原版发送端根本不重传**，回执不是"重传开关"。
#:
#: 反过来，``done`` 还有实际风险：如果发送端是"发一批、等回执再继续"，不回执会把
#: 它的窗口卡死 —— 真机上正好停在 118/137 不再动，形态吻合。所以恢复逐块回执，
#: 与对端保持对称。想复现 ``done``：环境变量 ``LINX_IMG_ACK=done``。
IMAGE_ACK_MODE = (os.environ.get("LINX_IMG_ACK") or "each").strip().lower()

#: 单聊内嵌图**每发一个数据报**之间的间隔（秒）。
#:
#: 原版单聊发图完全不节流：一张全屏截图 137 块 × ~550 字节 ≈ 75KB 会在一瞬间
#: 灌进 UDP 发送缓冲，而 Windows 默认只有 64KB ⇒ 后段 ``sendto`` 直接失败，
#: 发送端**发到 118 块就断了**（真机 2026-11-22 18:47 的日志：118/137 块、
#: 重复 0 次、系统 UDP 接收错误 0，缺的块根本没发出/没到达）。
#: 它发**群图**是节流的（实测 223 块跑 4.4 秒），所以群图没这个毛病。
#: 我们给单聊也补上 2ms：411 个包 ≈ 0.8 秒，用户感觉不到。
IMAGE_PACE = float(os.environ.get("LINX_IMG_PACE") or 0.002)

#: 本客户端对外声明的版本（写入扩展段，也用于回应 GETINFO）
CLIENT_VERSION = _CLIENT_VERSION

#: 原版周期广播的「群内最后序号」（§2.89 ⑯）。附加段形如
#: ``000000c6|12575810#\x00`` —— 前 8 位是"哪个命令的最后序号"，后面是序号。
#: 它就是 ⑮ 那条"seq 不落后于群水位"里的**水位**。
GROUP_SEQ_NOTICE_CMD = 0xCC

#: 同一个群的加群邀请在这个窗口内只问一次用户（秒）。
#:
#: 原版发邀请是"每 4 秒一轮、连发 10 次"，一轮里还会**先 C5 再 C9**（两条
#: 载荷不同、seq 也不同）。按键 ``(gid, seq)`` 去重挡不住 C5/C9 这一对，
#: 用户会看到两个一模一样的邀请框（1.8.21 修）。
#:
#: ★ 1.8.22：60 → 45。60 秒窗口比原版的 40 秒重发还长，用户关掉弹框后
#: **再点一次邀请会被整段挡掉**，表现成"重复这个动作就不出了"。45 秒刚好
#: 盖住 10 轮重发，又留出"重新点一次能立刻再看到"的余地。
INVITE_DEDUPE_SECONDS = 45.0


def parse_group_seq_notice(extra: str) -> int:
    """``0xCC`` 附加段 → 群水位序号；解析不出来给 0。

    实测样本（``unknown_cmd/0x00CC_01.bin``）：``000000c6|12575810#\\x00``。
    NUL 数量各家不同（§2.37），``str.strip()`` 去不掉 ``\\x00``，
    所以先整段替换再按 ``#`` / ``|`` 切。
    """
    body = (extra or "").replace("\x00", "").strip().split("#", 1)[0]
    parts = body.split("|")
    if len(parts) < 2:
        return 0
    try:
        return int(parts[1].strip())
    except (TypeError, ValueError):
        return 0


#: 在 ``BR_ENTRY``/``ANSENTRY``/``BR_ABSENCE`` 里一并声明的**能力位**。
#:
#: 这不是可选项：原版飞秋自己的 ANSENTRY 就是 ``0x00600003``，
#: 也就是 ``FILEATTACHOPT | ENCRYPTOPT | ANSENTRY`` —— 它用这两个位
#: 通告"我可以收发文件"。实测飞秋每个报文都带着它们。
#:
#: 我们只声明 ``FILEATTACHOPT``（本实现确实实现了文件收发），
#: **不**声明 ``ENCRYPTOPT`` —— 那是 RSA/RC2 密文信封，我们没有实现，
#: 声明了属于撒谎，对方真按密文发过来我们解不开。
CAPABILITY_OPTIONS = int(Option.FILEATTACHOPT)

#: 带 ``SENDCHECKOPT`` 的消息等多久没有 ``RECVMSG`` 回执就判为发送失败（秒）。
#:
#: 取值考虑：局域网 RTT 通常 < 10 ms，正常回执几乎瞬时到达；
#: 8 秒足够覆盖对端偶发卡顿，又不至于让用户盯着"已发送"等太久。
#: 原版飞秋的提示同样在数秒级别。
ACK_TIMEOUT_SECONDS = 8.0

#: 回执超时扫描的间隔（秒）。取值要明显小于 :data:`ACK_TIMEOUT_SECONDS`，
#: 否则"判定失败"会比实际超时晚一个扫描周期。
ACK_SWEEP_INTERVAL = 2.0

log = logging.getLogger("linx.service")


def _split_chunk_payload(raw: bytes) -> tuple[bytes, bool, bytes]:
    """把 ``<头部>#<NUL 若干><载荷>`` 切成 (头部, 是否切到, 载荷)（§2.35）。

    ``#`` 后面可能有 0~3 个 NUL/空白（原版是 1 个；别的客户端/版本不一定），
    这里一并吃掉，避免载荷开头混进 NUL 把整张 JPEG 弄坏。
    """
    idx = raw.find(b"#")
    if idx < 0:
        return raw, False, b""
    head = raw[:idx]
    pos = idx + 1
    while pos < len(raw) and raw[pos:pos + 1] in (b"\x00", b"\r", b"\n", b" "):
        pos += 1
    return head, True, raw[pos:]


#: 常见图片格式的魔数，用来给"# 之后到底有几个分隔字节"裁决。
_IMAGE_MAGICS = (
    b"\xff\xd8\xff",          # JPEG
    b"\x89PNG\r\n\x1a\n",     # PNG
    b"GIF87a",
    b"GIF89a",
    b"BM",                    # BMP
    b"LZW!",                  # 飞秋自家 LZW 压缩 DIB（原版发的就是它，§2.41）
)


def _chunk_payload_candidates(raw: bytes, chunk_size: int) -> list[tuple[int, bytes]]:
    """列出所有"跳 n 个分隔字节后正好剩 chunk_size 字节 + 纯 NUL 填充"的候选。"""
    idx = raw.find(b"#")
    if idx < 0 or chunk_size <= 0:
        return []
    body = raw[idx + 1:]
    out: list[tuple[int, bytes]] = []
    for skip in range(0, 4):
        if len(body) - skip < chunk_size:
            break
        tail = body[skip + chunk_size:]
        if all(byte in (0x00, 0x0D, 0x0A) for byte in tail):
            out.append((skip, body[skip:skip + chunk_size]))
    return out


def _infer_chunk_skip(raw: bytes, chunk_size: int) -> Optional[int]:
    """用**首块的图片魔数**定出 "``#`` 之后有几个分隔字节"（§2.38）。

    单看一个包，"缺分隔符 + 有尾 NUL"和"有分隔符 + 无尾 NUL"是**不可区分**的
    （都是 D=1）。但首块有 JPEG/PNG/GIF/BMP 魔数这个硬锚点，用它定下来、
    整张图后续的块都沿用，就不需要逐块猜了。
    """
    for skip, piece in _chunk_payload_candidates(raw, chunk_size):
        if piece.startswith(_IMAGE_MAGICS):
            return skip
    return None


def _take_chunk_payload(
    raw: bytes,
    chunk_size: int,
    offset: int = 0,
    skip_hint: Optional[int] = None,
) -> bytes:
    """从 ``<头部>#<分隔 NUL 若干><载荷><尾部 NUL>`` 里**精确**取出这一块（§2.38）。

    为什么不能沿用"跳过 # 后所有 NUL"：**载荷本身可能以 0x00 开头**。
    这时分隔符 NUL 和载荷首字节会被一起吃掉，症状就是用户日志里那句

        载荷不足：要 512 字节，只有 511

    于是这一块永远补不上，整张图卡在"收不齐"。

    做法：拿头部里的块长度当锚，枚举跳过 0~3 个分隔字节，只接受"取出
    chunk_size 字节后剩下的全是 NUL/CR/LF 填充"的起点；歧义时依次用
    ``skip_hint``（首块算出来的）、首块图片魔数、文档格式（1 个 NUL）裁决。
    """
    candidates = _chunk_payload_candidates(raw, chunk_size)
    if candidates:
        if skip_hint is not None:
            for skip, piece in candidates:
                if skip == skip_hint:
                    return piece
        if len(candidates) == 1:
            return candidates[0][1]
        if offset == 0:
            for _skip, piece in candidates:
                if piece.startswith(_IMAGE_MAGICS):
                    return piece
        for skip, piece in candidates:
            if skip == 1:  # 文档格式是 "# \x00 载荷"
                return piece
        return candidates[0][1]
    # 兜底：凑够长度就取（宁可把分隔符算进载荷，也别把整块丢掉）
    idx = raw.find(b"#")
    body = raw[idx + 1:] if idx >= 0 else b""
    if skip_hint is not None:
        # 已经知道这张图"跳几个分隔字节"了，哪怕数据不够也按它剥 ——
        # 这样报出来的"只有 N 字节"才是真实缺口，而不是把分隔符算进去。
        return body[skip_hint:] if len(body) > skip_hint else b""
    for skip in range(0, 4):
        if len(body) - skip >= chunk_size:
            return body[skip:skip + chunk_size]
    return body[:chunk_size]


#: 已知、但**业务上不需要处理**的命令号：只记一次日志，**不落盘、不每包刷日志**。
#:
#: ★ 1.9.66（§2.220）：用户问"这收到的究竟是干啥的"——把这两条查清后加白名单：
#:
#: * ``0x00CD``（205）：**群号通知**。附加段是群号的十进制串
#:   （实测 ``2267181541`` = ``0x872271E5``，就是群图占位里的 gid）。
#:   我们不用它：群图 gid 从占位明文取、群消息封套里也有。
#:   它带 ``SENDCHECKOPT``（205 是奇数）⇒ 通用回执会照常回 ``RECVMSG``。
#: * ``0x00D8``（216）：原版对**上线广播**的应答（"我看到你了"），附加段恒 ``0``。
#:   线上见到的命令值是 ``472`` = ``0xD8 | 0x100``（bit0=0，**不带** SENDCHECKOPT）。
#:
#: 这两条在原版正常运行时**每次上线/每次群消息都来**，以前每包一行
#: "暂未处理的命令" + 前 10 份落盘，会把 ``unknown_cmd/`` 刷满 ——
#: 真正的新命令就被淹了（§2.94 那条取证通道的意义也就没了）。
KNOWN_IGNORED_COMMANDS: frozenset[int] = frozenset({0x0000, 0x00CD, 0x00D8})
#: ``0x0000``（NOOPERATION）：飞秋 3.0.0.2 启动/重扫网络时会连发几条空操作，
#: 无业务含义（实测 4 连发，附加段为空），以前每包一行日志 + 落盘，纯噪音。


class LinxService:
    """IPMSG / 飞秋 协议服务。

    线程模型：报文接收在 transport 的接收线程中回调，
    所有回调（on_*）都会在该线程内被调用，UI 层需自行切换到主线程。
    """

    def __init__(
        self,
        user_name: str,
        *,
        host_name: Optional[str] = None,
        login_name: str = "",
        port: int = 2425,
        group: str = "我的好友",
        auto_reply: str = "",
        enable_multicast: bool = False,
        feiq_compat_ver: bool = True,
        group_port: Optional[int] = None,
        bind_ip: str = "",
        quiet_discovery: Optional[bool] = None,
    ) -> None:
        self.user_name = user_name

        #: ★ 1.9.76（§2.230）：True = 不广播上线/下线（测试与单机联调用）。
        #: 默认判定：**跑在 unittest 进程里**就默认关，或用环境变量
        #: ``LINX_NO_ANNOUNCE=1`` 强制关。真实应用不受影响。
        if quiet_discovery is None:
            quiet_discovery = (
                os.environ.get("LINX_NO_ANNOUNCE", "").strip().lower()
                not in ("", "0", "false", "no", "off")
                or "unittest" in sys.modules
            )
        self._quiet_discovery = bool(quiet_discovery)
        self.host_name = host_name or _default_host_name()
        self.login_name = login_name
        self.group = group
        self.auto_reply = auto_reply

        #: 本机所有 IPv4 地址，用于过滤自己发出的广播
        self._local_ips: set[str] = set()

        #: 对端最近一次发来报文所用的源端口。
        #: 标准 IPMSG 大家都用 2425，但端口是可配置的；沿用"回包发给源端口"
        #: 比硬编码 2425 更健壮，也让同一台机器上的多实例可以互相通信。
        self._peer_ports: dict[str, int] = {}
        #: 图片分块解析失败的限流记录（§2.35：同一对端同一原因只记一次日志）
        self._image_chunk_seen: set[tuple[str, str]] = set()
        #: 「``#`` 之后要跳过几个分隔字节」—— 首块用图片魔数算出来，
        #: 同一张图后续的块沿用（§2.38：单包分不清"缺分隔符"还是"缺尾 NUL"）
        self._image_skip: dict[tuple[str, str], int] = {}
        #: 每张图分块的到达时序 ``[首块时刻, 末块时刻, 块数]``，键 = ``(ip, 传输号)``。
        #:
        #: ★ 1.9.26（§2.166）：收不全时只报「缺 N 块」分不清两种完全不同的故障 ——
        #: 对端**喷完就停**（发送侧的问题，我们无能为力）还是我们自己**慢慢丢**
        #: （接收侧的问题，可以修）。加上「X 秒内到达 Y 块 / 平均 Z 块每秒」，
        #: 一看就知道是 0.1 秒内到齐后静默，还是稀稀拉拉一直有包在到。
        self._image_timing: dict[tuple[str, str], list] = {}
        #: 已经记过原始字节的 ``0xC1`` 来源 IP（每个对端只记一次，避免刷屏）。
        #:
        #: ★ 1.9.26（§2.166）：我们需要原版**作为接收方**发出的回执长什么样，
        #: 才能和我们自己发的回执逐字节 diff。以前这里只有 ``log.debug``，
        #: 而打包版没有控制台 —— 等于什么都看不到。
        self._ack_raw_logged: set[str] = set()

        #: 本进程刚发出的报文指纹 -> 发送时刻，用于识别"自己的广播被回环回来"。
        #:
        #: 为什么不用"来自本机 IP + 主机名相同"来判断：同机跑着**另一个**
        #: 客户端时（原版飞秋与本客户端联调就是这种），对方的主机名与我们在
        #: 同一台机器上、必然相同，那条规则会把真实对端当成自己而全部丢掉。
        self._own_packets: dict[tuple[int, int, str], float] = {}

        #: 声明过 UTF-8 能力的对端 IP。
        #:
        #: 默认**空** —— 也就是说默认按 GBK 讲话。原版飞秋全程 ANSI/GBK
        #: （证据见 ``constants.LEGACY_ENCODING`` 的注释），我们没有理由
        #: 送它 UTF-8 字节。只有对端率先在报文里带上 ``UTF8OPT``/``CAPUTF8OPT``
        #: 时，才把它记进来，之后对它的收发都切到 UTF-8。
        self._utf8_peers: set[str] = set()

        self.transport = UdpTransport(
            bind_ip=bind_ip,
            port=port,
            on_datagram=self._on_datagram,
            enable_multicast=enable_multicast,
            # 群消息通道：原版飞秋的组播组（§2.89）。与"发现用组播"是两条
            # 独立通道，关掉发现也照样要收群消息。
            group_channels=[gmsg.GROUP_MULTICAST_ADDR],
            group_port=group_port,
        )
        self._port = port

        #: 在线对端表，key = ip
        self.peers: dict[str, Peer] = {}
        self._peers_lock = threading.RLock()

        #: 状态
        self.absence = 0
        self.signature = ""
        self._running = False

        #: 本客户端版本字符串，用于回应 GETINFO
        self.version_string = CLIENT_VERSION

        #: 出站报文的 Ver 段。
        #:
        #: 实测（与原版飞秋 3.0.0.1 互通）：飞秋**接受** Ver 段为 ``"1"`` 的报文，
        #: 但它自己发的是 ``1_lbt6_0#128#<MAC>#0#0#0#4000#9`` 这种"能力信标"。
        #: 默认跟随飞秋格式，让对端把我们识别成同类客户端；
        #: 置 ``feiq_compat_ver=False`` 可退回规范要求的 ``"1"``。
        self.feiq_compat_ver = feiq_compat_ver
        self.packet_version = (
            feiq_version_string(primary_mac()) if feiq_compat_ver else PROTOCOL_VERSION
        )

        #: 群消息身份串（写进 Ver 段，同时当 Blowfish 密钥）。
        #:
        #: **必须与本机网卡 MAC 不同**：原版把"发送者 MAC == 自己 MAC"的组播包
        #: 当回声丢掉，同机联调时两边算出来是同一个 MAC，我们发的它一条都看不见
        #: （§2.89 规则 c）。``group_identity_mac()`` 把首字节的本地管理位置 1。
        self._group_mac = group_identity_mac()

        #: 群消息去重：``(发送方身份, gid, seq)`` → 收到时间。
        #:
        #: 三个理由：① 组播本来就可能重复投递（多网卡各收一份）；
        #: ② 原版的去重键就是这三元组（同 seq 重发会被它丢掉），我们照做才一致；
        #: ③ 我们自己也逐网卡各发一份，本机回环会收到多份。
        self._group_seen: dict[tuple[str, str, int], float] = {}
        self._group_seen_lock = threading.Lock()
        #: 解不开的 ``0x9A`` 盲答节流：ip -> 上次答的时间（§2.104）。
        #: 原版点一次「刷新」会连发好几条 0x9A（实测 40 秒内 10 条，含多网卡
        #: 重复投递），不节流就是一堆重复的 0x9B 打到群里。
        self._share_ping_at: dict[str, float] = {}
        #: 「刷新后的等待期」截止时间（``time.monotonic``）。见
        #: :meth:`_on_group_datagram` —— 窗口内收到的每条群报文都写一行日志，
        #: 否则"原版没答"和"原版答了但我们没记"永远分不开（0xCC 是静默的）。
        self._group_wait_until: float = 0.0

        #: ★ 1.8.35（§2.123）：对端最近一次 ``0x9A`` 的**未解密载荷**，
        #: key = 来源 IP -> 原始字节（原版是 33 字节，含尾字节）。
        #:
        #: ★★ 1.8.38（§2.126）真机实验纠正：原版**不理自己那条 0x9A 的回声**。
        #:   把 A 的载荷塞回给 A ⇒ 0/N 回包；把「另一台原版 B」的载荷发给 A
        #:   ⇒ 5/5 回 ``0xCC``。所以重放只能借**别人**的载荷，见
        #:   :meth:`foreign_share_request_payload` 和
        #:   :func:`linx.protocol.group_message.build_share_request_replay`。
        self._share_req_payload: dict[str, bytes] = {}
        #: 「即时重放」节流时间戳，避免原版连发 0x9A 时我们跟着刷屏。
        self._share_replay_at: dict[str, float] = {}
        #: ★ 1.8.38（§2.126）：最近有群报文往来的对端 IP -> monotonic 时间戳。
        #:   群成员表里存的是**静态 IP**，虚机重启/换网卡就过期：实测群 ttt 配
        #:   ``172.24.28.89``，真机却是 ``172.25.2.50``，刷新时单播全打空，
        #:   连 ``0x94`` 那条腿都因为 ``peers.get(旧IP) is None`` 而 ``asked=0``。
        self._group_active_ips: dict[str, float] = {}

        #: 已发出、等待 ``RECVMSG`` 回执的消息：key = (ip, 报文号) -> (消息, 发出时间)
        #:
        #: 存发出时间是为了做**回执超时**：原版飞秋不会替离线好友攒消息，
        #: 发不出去就直接报"发送失败"。超时扫描见 :meth:`sweep_ack_timeouts`。
        self._pending_acks: dict[tuple[str, int], tuple[Message, float]] = {}

        #: 飞秋私有分块图片（``SENDIMAGE 0xC0``）的拼装器。
        #: 原版把一张图切成 512 字节的块、每块发 3 遍，收端按偏移往总缓冲里填，
        #: 没有逐块确认 —— 详见 :mod:`linx.protocol.inline_image` 与 README §2.25。
        self._image_assembler = ImageAssembler()

        #: 图片"槽位"：``(ip, 传输号) -> Message``。
        #:
        #: 原版发图前先发一条正文含 ``/~#><传输号><B~`` 的 ``SENDMSG``，
        #: 那条消息就是图的落点。分块收齐后要往**这条消息**上挂图，
        #: 而不是另起一条 —— 否则聊天窗里会多出一个空消息（README §2.25）。
        self._image_slots: dict[tuple[str, str], Message] = {}

        #: ★ 1.9.17（§2.157）：**群聊内嵌图片**的槽位，key = 传输号。
        #:
        #: 原版在群里发截图时只发两样东西：① 群通道 ``0x400023`` 组播一条
        #: 正文为 ``/~#><tid><B~`` 的占位消息；② 单播 ``SENDIMAGE 0xC0`` 分块。
        #: 它**不发**单播 ``SENDMSG`` 占位（v161 日志 21:50:01 没有
        #: 「预告了一张图片」那行，只有「已收齐」）。所以只靠上面那个
        #: ``(ip, tid)`` 槽位表，收齐时 ``slot=None`` ⇒ 引擎新建一条
        #: **单聊** IMAGE 消息 —— 用户看到的「同时还收到了单聊信息」。
        #: 群占位消息落地时登记到这里，收齐时按 tid 兜底挂回群消息。
        self._group_image_slots: dict[str, Message] = {}

        #: ★ 1.9.18（§2.158）：``来源 IP -> (那条群 IMAGE 消息, 登记时刻)``。
        #: 原版群图实测（v163 库 23:13:35）群消息落地了、``kind=image``、
        #: 但 ``attachments=''`` —— 说明**按 tid 精确匹配没配上**（分块传输号
        #: ``272f41fb`` 与群占位里的号不一致，或单播占位先抢走了槽位）。
        #: 图 4 秒后收齐却没落点，界面只剩一个时间戳。这里按"同一来源最近
        #: 一条还没挂图的群图片消息"兜底，不依赖 tid 相等。
        #: 只登记 ``Direction.IN`` 的群消息，60 秒后自动失效。
        self._recent_group_images: dict[str, tuple[Message, float]] = {}

        #: 文件传输请求暂存：key = (ip, file_id) -> 本地路径
        self._outgoing_files: dict[tuple[str, int], str] = {}

        #: 已经**详录过原始字节**的未识别命令：``(命令低8位, 来源IP)``。
        #:
        #: 首次遇到某个未知命令时把报文 dump 出来，之后就只记一行 —— 未知命令
        #: 往往是第三方软件在同一端口上的心跳（可能每秒一发），不节流会把日志刷满；
        #: 而没有这条 dump，`0xD2`/`0xD8`/`0xB0` 这类悬案下次出现还是判不出来
        #: （§2.22 就是靠这个把 `0xD2` 判定成"窗口抖动的回应"的）。
        self._unknown_logged: set[tuple[int, str]] = set()

        #: ★ 1.9.71（§2.225）：`ip -> 对端真 MAC`。取自**每条入站报文封套的第 3 段**
        #: （飞秋的 Ver 段就长这样：`1_lbt6_0#<旗标>#<MAC>#…`）。
        #: 为什么要它：退群通知（0xC8）的身份必须是被移出者的 MAC，以前只有
        #: "收到过他的群消息"才记得住 —— 没聊过天就退群，会退化成**我们自己的 MAC**，
        #: 于是原版只打一行"XXX 离开了此群"却**不把他移出群**（用户实测）。
        self.peer_macs: dict[str, str] = {}

        #: 每个未知命令**落盘了几份**原始报文（上限见 :meth:`_dump_unknown`）。
        self._unknown_dumps: dict[int, int] = {}

        #: 白名单命令（:data:`KNOWN_IGNORED_COMMANDS`）**只记一次**，避免刷屏。
        self._ignored_logged: set[int] = set()

        #: 1.8.8：解不开的**原版群共享清单明文**单独计数（不与 UDP 原件抢 10 份）。
        self._group_share_plain_dumps: int = 0

        #: ★ 1.8.10 全量抓包（诊断开关，默认关）：环境变量 ``LINX_CAPTURE=1``
        #: 时把**每一条**入站 UDP 报文原样落到 ``unknown_cmd/raw/``。
        #:
        #: 为什么需要它：``_dump_unknown`` 只落"我们还不认识的命令"，而群共享
        #: 清单**很可能搭在已经认识的命令上**（0x94/0x95 共享清单、0xCD 成员、
        #: 甚至 0xC6）—— 那些一条都不会落盘，取证时就只能看见 0x9A/0xAC 这两个
        #: 壳子。2026-11-07 那轮样本里 4 份 0x9A 解出来只有 ``QUNMSGMARK#<gid>#``
        #: 头、没有任何清单，就是被这个盲区卡住的。
        self._capture_all = os.environ.get("LINX_CAPTURE", "").strip().lower() not in (
            "", "0", "false", "no", "off"
        )
        self._capture_seq: int = 0

        #: ★ 1.9.45（§2.194）**出站**全量抓包（诊断开关，默认关）：环境变量
        #: ``LINX_CAPTURE_OUT=1`` 时把每一条**真的发出去**的数据报原样落到
        #: ``unknown_cmd/out/``，文件名带序号/时刻/单播or组播/目标IP/端口/
        #: 命令号/长度 —— 落盘后可以离线复盘"对端到底看见了什么"。
        #:
        #: 为什么入站抓包（:meth:`_capture_datagram`）不够：§2.194 要钉死的是
        #: "**我们发的哪一条报文**让原版闪退"，而现场只剩日志里我自己拼的几行
        #: 十六进制（首块头 + 前 16 字节载荷）。真正逐字节的形状 —— 尾部有没有
        #: 多一个 ``\\x00``、第几块开始错位、发给哪几个 IP —— 只有原件能回答。
        self._capture_out = os.environ.get(
            "LINX_CAPTURE_OUT", ""
        ).strip().lower() not in ("", "0", "false", "no", "off")
        self._capture_out_seq: int = 0
        #: 已落盘的出站报文份数上限（一张 400 块的群图 × 3 人 = 1200 份）。
        self._capture_out_limit: int = 20000
        #: 出站抓包要发文件，发送线程可能多于一个（群图后台线程 + UI 线程）。
        self._capture_out_lock = threading.Lock()
        if self._capture_out:
            self.transport.on_send = self._capture_outbound
            log.info(
                "出站抓包已开启（LINX_CAPTURE_OUT=1）："
                "每条发出的数据报落到 unknown_cmd/out/"
            )

        # ---------------- 回调（由上层注入） ----------------

        self.on_peer_online: Optional[Callable[[Peer], None]] = None
        self.on_peer_offline: Optional[Callable[[Peer], None]] = None
        self.on_peer_updated: Optional[Callable[[Peer], None]] = None
        self.on_message: Optional[Callable[[Message], None]] = None
        self.on_message_read: Optional[Callable[[str, int], None]] = None
        """(对方IP, 报文号) —— 对方已读"""
        self.on_typing: Optional[Callable[[str, bool], None]] = None
        #: 对端双击我们（``OPEN_YOU`` 0x77）：(对方IP, 报头里的名字)。
        #: ★ 1.9.97（§2.262）：飞秋双击联系人会发这条，指望对方把聊天窗弹出来；
        #:   以前落在"暂未处理的命令"里，用户体验是"点了没反应"。
        self.on_open_chat: Optional[Callable[[str, str], None]] = None
        self.on_file_request: Optional[Callable[[str, list[Attachment], int], None]] = None
        """(对方IP, 附件清单, 原报文号) —— 对方发来文件邀约"""
        #: 内嵌图片（截图）：附件是**单张图片**且没有正文时走这条，
        #: 不走文件邀约队列 —— 接收端要能在聊天框里直接看到图（§2.14）。
        self.on_inline_image: Optional[Callable[[str, list[Attachment], int], None]] = None
        #: 飞秋私有分块图片（``SENDIMAGE 0xC0``）拼装完成。
        #: 与上面那条的区别是：这条**拿的是裸字节**，不经过 TCP 文件通道，
        #: 也没有附件；落盘与渲染由上层决定（README §2.25）。
        #:
        #: 第 4 参是**槽位消息** —— 原版发图前那条正文为 ``/~#>传输号<B~`` 的
        #: ``SENDMSG``。有它就把图挂到这条消息上，别另起一条空消息。
        self.on_inline_image_data: Optional[
            Callable[[str, bytes, str, Optional[Message]], None]
        ] = None
        self.on_transfer_request: Optional[Callable[[str, int, int, str], None]] = None
        """(对方IP, 报文号, 文件号, 请求类型) —— 请求类型为 'file' 或 'dir'"""
        self.on_log: Optional[Callable[[str], None]] = None

        # ---- 本复写版私有扩展（1.6.0，§2.82 / §2.83）----
        #: 收到**原版通道**的群消息（组播 ``0x400023``）：(解好的报文, 来源 IP)
        #:
        #: 1.8.0 起群消息只走这条：组播 + Blowfish，原版与本版天然互通。
        #: 老的私有 ``0x7B`` 点对点通道已删除（2026-11-05）。
        self.on_group_wire: Optional[
            Callable[[gmsg.GroupMessage, str], None]
        ] = None
        #: 收到任何一条**能解开的**组播群报文时通知 ``(gid, seq)`` —— 心跳也算。
        #:
        #: 用途只有一个：抬高我们发消息时用的 ``seq``。原版只收 ``seq`` 不落后于
        #: 群内已接收最大值的消息（§2.89 ⑮），而原版自己的 ``seq`` 是「开机毫秒」，
        #: 比我们开机晚/早都不一定。心跳每秒几条，靠它能很快摸到群里的真实水位，
        #: 不必等到有人真的说话。
        self.on_group_seq: Optional[Callable[[str, int], None]] = None
        #: ★ 1.8.6：``0xCC`` 广播的**全局群水位**（不带 gid，原版是进程级
        #: GetTickCount 序号）。以前这条被当未知命令丢掉，本版开机比虚机晚时
        #: 发出的 seq 远低于水位 ⇒ 原版**静默丢弃**所有群消息。
        self.on_group_floor: Optional[Callable[[int], None]] = None
        #: 收到别人的**加群邀请**（原版 ``0xC5`` / ``0xC9``，§2.90）：(邀请, 来源IP)
        #:
        #: ★ 这条以前根本没有 —— 邀请报文的封套第 6 段是密文头长度（24/32），
        #: 于是它会先被当成群消息、`parse_datagram` 又以"没有 QUNMSGMARK 前缀"
        #: 判成 None 直接丢掉。用户看到的就是"别人邀请我加群，本版一声不响"。
        self.on_group_invite: Optional[
            Callable[[ginv.GroupInvite, str], None]
        ] = None
        #: 收到 ``0xC6`` 群成员身份上报：(群标识, seq, 来源IP, 发送方MAC)
        #:
        #: 这一条决定"群里能不能看到人"——原版靠它把发送者累积进成员表，
        #: 而不是靠 ``C9`` 群资料广播（§2.90 ⑪）。
        self.on_group_presence: Optional[
            Callable[[str, int, str, str], None]
        ] = None
        #: ★ 1.8.12 群成员退群通知 ``0xC8``：(群标识, seq, 来源IP, 发送方 MAC, 正文)
        #:
        #: 明文是 ``(主机名)(MAC) 离开了此群.``。它和群文本共用同一套封套与
        #: ``QUNMSGMARK`` 头，``parse_datagram`` 能解开，但命令号不是
        #: ``0x400023`` ⇒ 以前落到"不是文本就丢"那一支，**静默消失**（§2.98）。
        self.on_group_member_leave: Optional[
            Callable[[str, int, str, str, str], None]
        ] = None
        #: ★ 1.8.7 群共享清单（§2.93）：``0x9A`` 请求 / ``0xAC`` 清单通告。
        #: 反汇编 ``FUN_007ff090`` 定案的命令号，走同一条 QUNMSGMARK 群通道。
        self.on_group_share_request: Optional[
            Callable[[str, str, str], None]
        ] = None                       # (gid, 发送方 MAC, 来源 IP)
        self.on_group_share_list: Optional[
            Callable[[str, str, str, str], None]
        ] = None                       # (gid, 发送方 MAC, 来源 IP, 正文明文)
        #: ★ 1.8.16（§2.104）：收到一条**我们解不开**的 ``0x9A`` 群共享请求。
        #:
        #: 原版的 ``0x9A`` 用**它本机一个不透明字段**当 Blowfish 密钥（不是封套里
        #: 那个 MAC），所以 :func:`group_message.parse_datagram` 必然返回 ``None``
        #: —— 拿不到 gid，也就走不到上面的 ``on_group_share_request``。
        #: 但"它想让我报清单"这件事本身是能从命令号看出来的（命令号在包头，
        #: 不用解密）。我们**发的** ``0x9B`` 用自己 MAC 加密、封套里也写着，
        #: 对端理论上解得开 ⇒ 干脆盲答一份，让原版的群共享窗至少能看到我们的条目。
        #: 参数：来源 IP。
        self.on_group_share_ping: Optional[Callable[[str], None]] = None
        #: ★ 1.8.26（§2.117）：群里有人要**下载**我们共享的某个条目（原版 ``0x9C``）。
        #: 参数 ``(gid, key, ip)``，key 形如 ``2_10:24`` = ``<清单序号>_<时:分>``。
        #: 载荷里**没有文件名** —— 必须拿 0x9B 里同一序号的条目反查本地路径。
        self.on_group_share_download: Optional[
            Callable[[str, str, str], None]
        ] = None
        #: 已经报给上层的邀请 / 上报 ``{(群标识, seq): 时间}`` —— 原版会重发 10 次。
        self._invite_seen: dict[str, float] = {}
        self._invite_seen_lock = threading.Lock()
        #: 对方请求我的共享清单 ``SHARELISTREQ(0x7E)``：(对方IP, 相对路径)
        #: 路径为空 = 要根清单；非空 = 要那个目录的下一层
        self.on_share_list_request: Optional[Callable[[str, str], None]] = None
        #: 收到对方的共享清单 ``SHARELISTANS(0x7F)``：(对方IP, 条目列表)
        self.on_share_list: Optional[Callable[[str, list], None]] = None
        #: 对方要下载我共享目录里的文件 ``SHAREGET(0x7C)``：(对方IP, 文件名)
        self.on_share_get: Optional[Callable[[str, str, str], None]] = None

        # ---- 原版飞秋的「文件共享」（1.6.1，§2.84）----
        #
        # 这一组**不是**我们发明的命令，是 `feiq.exe` 自己那套 ⇒ 能与原版互通。
        # 与上面三条私有命令**并存**：对端是本版就走 0x7E/0x7F，对端是原版就走
        # 0x94/0x90，界面不用关心是谁 —— 分流在 engine 里做。
        #: 对方请求**公开**（无密码）共享列表 ``SHARE_PUB_REQ(0x94)``：(对方IP)
        self.on_share_public: Optional[Callable[[str], None]] = None
        #: 对方请求共享列表 ``SHARE_LIST_REQ(0x90)``：(对方IP)
        #: 原版有共享密码时，这一路先回 ``Error:Input Password!``。
        #: ★ 1.9.0：改名叫 ``on_orig_share_list`` —— 它和私有通道的
        #:   ``on_share_list``（0x7F，带条目列表）**签名不同**，同名会被覆盖，
        #:   结果私有的把原版的挤掉了（改名时踩过）。
        self.on_orig_share_list: Optional[Callable[[str], None]] = None
        #: 对方提交共享密码 ``SHARE_PWD(0x92)``：(对方IP, 附加段文本, **原始字节**)
        #:
        #: ★ 给的是原始附加段（含 NUL、含其它段），不是 ``extra_scalar`` ——
        #: 密码在第二段时前者能救回来，后者只会得到空串（1.6.7 修）。
        #: ★ 1.7.5 起多给一份**原始字节**：密码在线上是逐字节 ``^0x7F`` 加扰的，
        #: 加扰后可能不是合法 GBK，`extra` 那条路已经解码坏了（§2.86 ⑲）。
        self.on_share_password: Optional[Callable[[str, str, bytes], None]] = None
        #: 本版通道的清单应答里带错误（要密码）：(对方IP, 错误码)
        self.on_share_list_error: Optional[Callable[[str, str], None]] = None
        #: 收到原版列表应答 ``0x91``/``0x95``：(对方IP, 载荷原文, 命令号低字节)
        #:
        #: 载荷**不做解析**就往上传：它可能是条目串，也可能是 ``Error:…`` 错误串，
        #: 由 ``linx.model.share_proto`` 去分（那一层才有单测）。
        self.on_share_answer: Optional[
            Callable[[str, str, int], None]
        ] = None
        #: 对方要下载我共享列表里的某一项 ``0x93``：(对方IP, 载荷原文)
        #: 载荷是 ``序号_HH:MM``，解析在 ``linx.model.share_proto.parse_download_request``。
        self.on_share_download: Optional[Callable[[str, str], None]] = None
        #: 对方要下载共享目录里的**某个具体文件** ``0x97``：(对方IP, 载荷原文)
        #: ★ 1.9.3（§2.142）：原版在**从聊天窗打开的那扇共享窗**里点下载发的是
        #: 这条，不是 ``0x93``。以前它落进"暂未处理的命令"，日志里只留下一条
        #: ``UNKNOWN_0x97`` —— 用户看到的就是"点下载没反应"。
        self.on_share_get_file: Optional[Callable[[str, str], None]] = None
        #: 对方要打开我共享里的某个子目录：(对方IP, 载荷原文, 请求命令号)
        #: 请求命令号是 ``0x98``（原版实际发的）或 ``0x96``（同构的老写法），
        #: **应答命令号要跟它配对**（0x96→0x95、0x98→0x99，见 §2.136）。
        self.on_share_open_dir: Optional[
            Callable[[str, str, int], None]
        ] = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def _build(self, command: Command, **kwargs) -> "pkt.Packet":
        """构造出站报文的统一入口。

        三件事：
          1. 注入 Ver 段 —— 所有出站报文都带同一份版本信标，散落在 15 个
             调用点上手工传参太容易漏；
          2. 按对端能力补齐 ``UTF8OPT``（见 :meth:`_out_options`）；
          3. 登记"报文指纹"，供 :meth:`_on_datagram` 识别自己的回声。

        :param peer_ip: 目标对端 IP；广播/组播类报文传 ``None``。
            它决定用 UTF-8 还是 GBK，以及要不要声明 ``UTF8OPT``：
            对端没声明过 UTF-8 就不要声明，否则是本末倒置 ——
            我们声称发的是 UTF-8，实际发的却是 GBK，更高级的客户端反而会读错。
        """
        peer_ip = kwargs.pop("peer_ip", None)
        kwargs["options"] = self._out_options(peer_ip, int(kwargs.get("options", 0)))
        kwargs.setdefault("version", self.packet_version)
        packet = pkt.build(command, **kwargs)
        # 把编码决策随报文带上，:meth:`_wire` 直接用，避免调用点各写一遍
        packet.encoding = self._peer_encoding(peer_ip)  # type: ignore[attr-defined]
        self._own_packets[
            (packet.packet_no, packet.command, packet.sender_name)
        ] = time.time()
        if len(self._own_packets) > 1024:
            self._prune_own_packets()
        return packet

    def _peer_encoding(self, ip: Optional[str]) -> str:
        """对端该用哪种编码收我们的字节。

        默认 GBK：飞秋与老版飞鸽传书都只看 ANSI 代码页，
        发 UTF-8 会让它们的列表和正文全是乱码（实测现象）。
        """
        return DEFAULT_ENCODING if ip in self._utf8_peers else LEGACY_ENCODING

    def _out_options(self, ip: Optional[str], base: int = 0) -> int:
        """按对端能力决定要不要声明 ``UTF8OPT``。"""
        if ip in self._utf8_peers:
            return base | int(Option.UTF8OPT)
        return base & ~int(Option.UTF8OPT)

    def _wire(self, packet: "pkt.Packet", ip: Optional[str] = None) -> bytes:
        """把报文序列化成发给 ``ip`` 的字节串（编码与选项位保持一致）。"""
        encoding = getattr(packet, "encoding", None) or self._peer_encoding(ip)
        return packet.to_bytes(encoding)

    def _prune_own_packets(self, max_age: float = 120.0) -> None:
        """清掉过期的自发报文指纹。

        只保留两分钟窗口：足够覆盖同网段广播的回环延迟，
        也不会让字典无限膨胀（每发一条消息就多一条记录）。
        """
        cutoff = time.time() - max_age
        for key in [k for k, ts in self._own_packets.items() if ts < cutoff]:
            self._own_packets.pop(key, None)

    def _is_own_echo(self, packet: "pkt.Packet", remote_ip: str) -> bool:
        """判断这条报文是不是自己发出去又被绕回来的。

        主判据是**报文指纹**（报文号 + 命令字段 + 发送者名）—— 报文号取自
        时间戳且单调递增，撞车概率极低。
        兜底判据只认"身分完全一致"（同 IP + 同主机名 + 同用户名）的情况。
        """
        key = (packet.packet_no, packet.command, packet.sender_name)
        if key in self._own_packets:
            return True
        return (
            remote_ip in self._local_ips
            and packet.sender_host == self.host_name
            and packet.sender_name == self.user_name
        )

    def _note_encoding_capability(self, ip: str, packet: "pkt.Packet") -> None:
        """记下对端是否支持 UTF-8（单向升级，不会退回）。

        为什么单向：能力是客户端**版本**的属性，不会在一次会话里消失。
        而广播里偶发的一条没有能力位的报文，不应该让已经协商好的编码来回抖动。
        """
        if packet.command & UTF8_OPTIONS and ip not in self._utf8_peers:
            self._utf8_peers.add(ip)
            self.log(f"{ip} 声明支持 UTF-8，已切换该对端编码")

    def start(self) -> None:
        """启动服务并广播上线。"""
        self.transport.start()
        self._local_ips = {i.ip for i in self.transport.interfaces}
        self._local_ips.add("127.0.0.1")
        self._running = True
        self.log(f"服务已启动，端口 {self._port}，本机地址 {sorted(self._local_ips)}")
        # ★ 1.9.97（§2.263）：把线上身份标识打出来 —— 多网卡机器上 MAC 一旦
        #   漂移，飞秋就会当成"换了个人"（缓存里同 IP 两条不同 MAC），
        #   现场排障时这行是唯一能直接对照的东西。
        if self.feiq_compat_ver:
            self.log(f"飞秋身份标识（Ver 段）：{self.packet_version}")
        # ★★ 1.9.76（§2.230）：测试里起的服务**不许向真实局域网广播**。
        #   以前每跑一次 `tests.test_loopback` / `test_engine`，这台机器就会以
        #   夹具身份（`A` / `ha`）往 255.255.255.255 喊一次上线，退出再喊下线 ——
        #   用户正在用的客户端就会凭空多出一个"A 用户"，随后又收到"A 下线"。
        #   用户实测反馈："A 用户哪来的？"
        if not self._quiet_discovery:
            self.entry()

    def stop(self) -> None:
        """广播下线并关闭。"""
        if not self._running:
            return
        try:
            if not self._quiet_discovery:
                self.exit_broadcast()
        except Exception:
            pass
        self._running = False
        self.transport.stop()
        self.log("服务已停止")

    @property
    def is_running(self) -> bool:
        return self._running

    # ------------------------------------------------------------------
    # 出站：成员发现
    # ------------------------------------------------------------------

    def entry(self, absence: Optional[int] = None, quiet: bool = False) -> None:
        """广播上线（``IPMSG_BR_ENTRY``）。

        附加段携带用户名，飞秋还会追加登录名/分组/签名等扩展字段。

        :param quiet: True = 不写 UI 日志 —— 在线状态跟踪每分钟拿它当
            心跳（§2.28），刷屏的话日志面板就全是"广播上线"了。
        """
        # ★ 2026-12-19：测试/静默模式下**所有**上线广播都要拦住 —— 不只 start()。
        #   refresh() / 心跳 heartbeat() / 改状态 / 加网段都会走到这里；漏一条就
        #   会让测试夹具身份（A@ha）在真实局域网里"复活"。
        if self._quiet_discovery:
            return
        wire = self._entry_wire(absence)
        # 广播用 GBK：受众里一定混着飞秋/老飞鸽，UTF-8 昵称在它们那边是乱码
        n = self.transport.broadcast(wire)
        if not quiet:
            self.log(f"广播上线 → {n} 个目标")

    def _entry_wire(self, absence: Optional[int] = None) -> bytes:
        """构造一条 ``BR_ENTRY`` 上线报文（与 :meth:`entry` 广播的是同一份）。"""
        options = CAPABILITY_OPTIONS
        if absence is None:
            absence = self.absence
        if absence:
            options |= int(Option.ABSENCEOPT)

        extra = self._build_entry_extra(absence)
        p = self._build(
            Command.BR_ENTRY,
            sender_name=self.user_name,
            sender_host=self.host_name,
            extra=extra,
            options=options,
        )
        return self._wire(p)

    def probe_host(self, host: str, port: Optional[int] = None) -> bool:
        """向单个地址**单播**一条上线报文（"网段好友"探测用）。

        与广播的区别：不惊动本网段其他人，只问指定的那台；对端若在线会回
        ``ANSENTRY``，走正常收包路径进入好友表。
        """
        return bool(self.transport.send(self._entry_wire(), host, port))

    def exit_broadcast(self) -> None:
        """广播下线（``IPMSG_BR_EXIT``）。"""
        if self._quiet_discovery:
            return
        p = self._build(
            Command.BR_EXIT,
            sender_name=self.user_name,
            sender_host=self.host_name,
        )
        self.transport.broadcast(self._wire(p))
        self.log("广播下线")

    def refresh(self, clear: bool = False) -> None:
        """刷新用户列表。

        飞秋的"刷新"菜单对应重新广播 ``BR_ENTRY``；
        ``clear=True`` 时先清空列表（对应"清空用户列表刷新"）。
        """
        if clear:
            with self._peers_lock:
                self.peers.clear()
        self.entry()

    def set_absence(self, absence: int, signature: Optional[str] = None) -> None:
        """切换用户状态（``IPMSG_BR_ABSENCE``）。

        ``signature=None`` 表示"只改状态，签名保持原样"；
        **传空串是明确要求清空签名** —— 所以这里必须判 ``is None`` 而不是真值，
        否则用户永远清不掉自己的个性签名（空串被当成"没传"）。
        """
        self.absence = absence
        if signature is not None:
            self.signature = signature
        if self._quiet_discovery:
            return
        p = self._build(
            Command.BR_ABSENCE,
            sender_name=self.user_name,
            sender_host=self.host_name,
            extra=self._build_entry_extra(absence),
            options=CAPABILITY_OPTIONS | int(Option.ABSENCEOPT),
        )
        self.transport.broadcast(self._wire(p))
        self.log(f"状态切换为 {absence}")

    def add_subnet(self, address: str) -> None:
        """添加其他网段好友（飞秋同名功能）。"""
        self.transport.add_target(address)
        self.log(f"加入跨网段目标 {address}")
        self.entry()

    # ------------------------------------------------------------------
    # 出站：消息
    # ------------------------------------------------------------------

    def send_text(
        self,
        peer: Peer,
        text: str,
        *,
        need_ack: bool = True,
        broadcast: bool = False,
        multicast: bool = False,
        attachments: Optional[list[Attachment]] = None,
        extra_signature: bool = True,
        command: int = Command.SENDMSG,
        kind: Optional[MessageKind] = None,
        version: Optional[str] = None,
    ) -> Message:
        """发送文本消息。

        :param need_ack: 置 ``SENDCHECKOPT``，对方需回 ``RECVMSG``
        :param broadcast: 置 ``BROADCASTOPT``，用于"多人群发"
        :param multicast: 置 ``MULTICASTOPT (0x800)`` —— **"多人发送"标记**（§2.144）。
            原版收到后会在消息头补 `` (多人发送)``（``feiq.exe`` 渲染侧判
            ``option & 0x800``）。注意它和 ``broadcast`` 是两个不同的位：
            广播是"发给全体"，多人发送是"分别发给选中的几个人"。
        :param attachments: 附件列表，非空时自动置 ``FILEATTACHOPT``
        :param command: 命令号。默认 ``SENDMSG`` —— **文本和内嵌图片的槽位消息都
            用它**。⚠️ 不要用私有 ``SENDIMAGE(0xC0)`` 发附件清单：0xC0 的载荷
            不是清单而是「头部 + 分块 JPEG」（README §2.25，真机定案），
            清单载荷会被飞秋整包丢弃（连 RECVMSG 都不回）。0xC0 由
            :meth:`send_inline_image` 独占。
        :param kind: 消息种类。留空时按"有附件 = FILE，无附件 = TEXT"推断
        """
        options = 0
        if need_ack:
            options |= int(Option.SENDCHECKOPT)
        if broadcast:
            options |= int(Option.BROADCASTOPT)
        if multicast:
            options |= int(Option.MULTICASTOPT)
        if attachments:
            options |= int(Option.FILEATTACHOPT)

        # 附加段结构： 正文 \0 附件清单 \0 扩展信息
        segments = [text]
        if attachments:
            segments.append(encode_attachments(attachments))
        # 飞秋的扩展段：个性签名 / 版本 / 登录名。多一个分段对老客户端无害。
        if extra_signature:
            segments.append(self._build_extension_segment())
        extra = "\x00".join(segments)

        p = self._build(
            command,
            sender_name=self.user_name,
            sender_host=self.host_name,
            extra=extra,
            options=options,
            peer_ip=peer.ip,
            **({"version": version} if version else {}),
        )

        if kind is None:
            kind = MessageKind.FILE if attachments else MessageKind.TEXT
        msg = Message(
            peer_ip=peer.ip,
            text=text,
            direction=Direction.OUT,
            kind=kind,
            state=MessageState.SENT if need_ack else MessageState.ACKED,
            packet_no=p.packet_no,
            peer_name=peer.name,
            peer_host=peer.host,
            attachments=list(attachments or []),
            # 「多人发送」标记要跟着消息一起记 —— 自己发出去的这条在界面上
            # 同样显示 `` (多人发送)``（原版收发共用一段渲染代码）。
            multicast=bool(multicast),
        )

        wire = self._wire(p, peer.ip)
        # 诊断（README §2.51）：把**我们自己发的**附件邀约原始字节也留一份，
        # 好跟对端（原版）发的邀约做 byte diff。只对"文件夹"记全量 hex ——
        # 这是唯一还查不出原因的链路；逐个文件发 200 张图时不能刷屏。
        if attachments and any(a.is_directory for a in attachments):
            self.log(
                f"发出附件邀约原始字节 {len(wire)} 字节 → {peer.ip}：{wire.hex()}"
            )
        ok = self._send_to(peer.ip, wire)
        if not ok:
            # 原版飞秋**不替离线好友攒消息**：发不出去就直接报失败，
            # 让用户在气泡上看到"发送失败"，而不是悄悄排队、等对方上线再补发。
            msg.state = MessageState.FAILED
            msg.error = "网络发送失败"
            self.log(f"发给 {peer.ip} 的消息发送失败")
        elif need_ack:
            with self._peers_lock:
                self._pending_acks[(peer.ip, p.packet_no)] = (msg, time.time())
        return msg

    def _image_version(self) -> str:
        """图片链路（槽位 + 0xC0 分块）的 Ver 段：能力段用 **262272**（0x40080）。

        ★ 2026-12-19：原版单聊 0xC0 原件（`_cap/cap.pcap`）里，原版发图时的
        槽位 ``SENDMSG``、``SENDINPUTING`` 和每条 ``0xC0`` 分块的 Ver 段第 2 段
        都是 **262272**，不是普通消息的 ``128``。群图分块早已按 262272 对齐
        （§2.200），单聊这条一直漏着。

        ``feiq_compat_ver=False`` 时保持协议原样（"1"），不伪造能力位。
        """
        if not self.feiq_compat_ver:
            return self.packet_version
        return feiq_version_string(primary_mac(), flag=GROUP_IMAGE_FLAG)

    def send_inline_image(
        self,
        peer: Peer,
        data: bytes,
        *,
        name: str = "",
        repeat: int = IMAGE_REPEAT,
        local_path: Optional[str] = None,
    ) -> Message:
        """按飞秋原生方式发一张**内嵌图片**（``SENDIMAGE 0xC0`` 分块 JPEG）。

        载荷格式来自真机抓包，见 :mod:`linx.protocol.inline_image` 与 README §2.25。
        这是唯一能让**原版飞秋把图直接画在聊天框里**的办法 —— 走
        ``SENDMSG + 图片附件`` 只会让它显示「发送了 1 个文件，请在右侧接收」。

        两步走（顺序不能反）：

        1. 先发一条普通 ``SENDMSG``，正文就是占位标记 ``/~#><传输号><B~`` ——
           那条消息是"图放在哪里"的槽位。**只发分块不发这条，对方一个字都不显示**。
        2. 再按 512 字节切块发 ``SENDIMAGE``。

        :param data: 整张图的字节。原版发的就是 **JPEG**（`ff d8 ff e0`），
            调用方负责先转码，否则新版飞秋可能解不出来。
        :param repeat: 每块重复次数，默认与原版一致（3）。原版在**收不到回执**时
            就是这样重复的；我们暂时固定重复，不依赖回执。
        :param local_path: 本地文件路径，仅用于界面把刚发的那张图渲染出来。
        """
        chunks = split_image(data)
        tid = ImageHeader.parse(chunks[0][0]).transfer_id  # type: ignore[union-attr]
        img_ver = self._image_version()
        # ① 槽位消息：正文只有标记，飞秋据此在聊天流里留出位置。
        #    选项位与原版一致（`0x120` = SENDMSG | SENDCHECKOPT，要回执）。
        #    Ver 段能力位用 262272（原版图片链路实测，见 `_image_version`）。
        msg = self.send_text(
            peer, make_marker(tid), need_ack=True, version=img_ver
        )
        msg.kind = MessageKind.IMAGE
        att = Attachment(
            file_id=0,
            name=name or f"图片{guess_mime(data)}",
            size=len(data),
            local_path=local_path,
        )
        msg.attachments = [att]
        sent = 0
        for header_text, blob in chunks:
            # ★ 2026-12-19：**不许补尾随 NUL**。`_cap/cap.pcap` 里原版单聊 0xC0
            #   的 30719 条分块，`\x00` 之后的字节数 **恰好 == chunk_size**（无尾巴）。
            #   原版解析器把这一段按"实际载荷长" memcpy 进 GlobalAlloc(total)
            #   的缓冲：多 1 个 NUL 就写到缓冲末尾之外。小图堆块按 16 对齐有
            #   padding 吃了这一字节（16233）；大图 60624 % 16 == 0 没 padding →
            #   踩坏堆 → 原版闪退（1280x696、60624 字节这次）。
            payload = header_text.encode("ascii") + b"\x00" + blob
            # ★ 2026-12-19：一块只 build 一次，重复发送**复用同一个 packet_no**。
            #   原版重发同一块时包号不变（`_cap/cap.pcap`：同一个 packet_no 连发
            #   多遍，整轮重发才换新号）。以前每遍都 `_build` 一个新号，原版
            #   会把同一块当成多个不同报文重复处理。
            p = self._build(
                Command.SENDIMAGE,
                sender_name=self.user_name,
                sender_host=self.host_name,
                extra="",
                options=int(Option.FILEATTACHOPT),
                peer_ip=peer.ip,
                version=img_ver,
            )
            if not msg.packet_no:
                msg.packet_no = p.packet_no
            wire = self._wire_with_raw_extra(p, payload, peer.ip)
            for _ in range(max(1, repeat)):
                if self._send_to(peer.ip, wire):
                    sent += 1
                if IMAGE_PACE > 0:
                    # ★ 1.9.25（§2.165）：**必须给发送留一点间隔**。
                    #   Windows 的 UDP 发送缓冲默认只有 64KB，一张全屏截图
                    #   （137 块 × ~550 字节 ≈ 75KB）一瞬间灌进去，后段的
                    #   ``sendto`` 会直接失败 —— 真机上原版就是这么把一张
                    #   137 块的图**发到 118 块就断了**，接收端永远凑不齐
                    #   （日志：「118/137 块，重复 0 次」；系统 UDP 接收错误 0）。
                    #   411 个包 × 2ms ≈ 0.8 秒，用户感觉不到，但不会再
                    #   把自己（或对端）的发送缓冲打爆。
                    time.sleep(IMAGE_PACE)
        expected = len(chunks) * max(1, repeat)
        if sent < expected:
            # 发不全也要**说话**：对端会收到一张永远凑不齐的图，
            # 我们这边的日志必须留证据（以前只有 sent==0 才记）。
            self.log(
                f"⚠ 内嵌图片只发出 {sent}/{expected} 个数据报 → {peer.ip}"
                f"（发送缓冲打满？对端可能收不全）"
            )
        if not sent:
            msg.state = MessageState.FAILED
            msg.error = "网络发送失败"
            self.log(f"发给 {peer.ip} 的图片发送失败")
        else:
            self.log(
                f"已发送内嵌图片 {att.name}（{len(data)} 字节 / {len(chunks)} 块 "
                f"× {repeat} 遍 = {sent} 个数据报）→ {peer.ip}"
            )
        return msg

    def _wire_with_raw_extra(
        self, packet: "pkt.Packet", raw_extra: bytes, ip: Optional[str] = None
    ) -> bytes:
        """序列化报文，但附加段用**原始字节**（不经过 str 编解码）。

        为什么必须单开一条路：``SENDIMAGE`` 的附加段后面跟着**JPEG 二进制**，
        里面有大量 ``\\x00`` 和非法 GBK 序列。走 ``Packet.extra`` 那套
        （先解码成 str、再按 GBK/UTF-8 编回去）会把图片字节改坏，
        收端拼出来的图必然是花屏或干脆解不开。
        """
        encoding = getattr(packet, "encoding", None) or self._peer_encoding(ip)
        head = (
            f"{packet.version}:{packet.packet_no}:{packet.sender_name}:"
            f"{packet.sender_host}:{packet.command}:"
        ).encode(encoding, errors="replace")
        return head + raw_extra

    def reply_pubkey_request(self, remote_ip: str, packet_no: int) -> bool:
        """应答对端的 ``GETPUBKEY(0x72)``：回一条空的 ``ANSPUBKEY(0x73)``。

        ★ 1.9.96（§2.261）：飞秋 3.0.0.2 会周期性发 0x72，并挂 1500ms 重发
        定时器（``RETRYMSEC_STR=1500``）；**收不到应答就判"用户已下线"**，
        用户实测两台物理机之间 15 分钟重发 30+ 包、消息始终发不出去。

        语义还没定案（"取公钥"和"存活探测"两种解释都成立），所以这里先回
        **同报文号、空载荷**的 0x73：不假设任何密钥格式，只让对端走出重发循环。
        它接下来发什么，会被 ``unknown_cmd/`` 原样落盘 —— 那才是定案依据。

        :return: 有没有真的把回包发出去（测试/排障用）。
        """
        try:
            p = self._build(
                Command.ANSPUBKEY,
                sender_name=self.user_name,
                sender_host=self.host_name,
                packet_no=packet_no,
                peer_ip=remote_ip,
            )
            return self._send_to(remote_ip, self._wire(p, remote_ip))
        except OSError:
            log.warning("应答 0x72 失败（%s）", remote_ip, exc_info=True)
            return False

    def send_knock(self, peer: Peer) -> Message:
        """窗口抖动（飞秋 ``IPMSG_KNOCK`` 0xD1）。"""
        p = self._build(
            Command.KNOCK,
            sender_name=self.user_name,
            sender_host=self.host_name,
            peer_ip=peer.ip,
        )
        self._send_to(peer.ip, self._wire(p, peer.ip))
        return Message(
            peer_ip=peer.ip,
            direction=Direction.OUT,
            kind=MessageKind.KNOCK,
            state=MessageState.ACKED,
            packet_no=p.packet_no,
        )

    def send_group_message(
        self, peer: Peer, text: str, group_id: str, group_name: str
    ) -> Message:
        """【已废弃】群消息不再点对点发，改走组播 :meth:`send_group_datagram`。

        保留这个名字只为拦住老调用方 —— 真发出去了反而会让同一个群里
        出现两条一样的消息（一条组播、一条私有），比直接报错更难查。
        """
        raise RuntimeError(
            "群消息已改为组播通道（0x400023），请调用 send_group_datagram()"
        )

    @property
    def group_identity(self) -> str:
        """本机在群里的身份串（12 位十六进制，同时是加密密钥）。"""
        return self._group_mac

    def send_group_datagram(
        self, wire_gid: str, seq: int, text: str
    ) -> bool:
        """往群聊组播组发一条群消息（原版 ``0x400023``，§2.89）。

        :param wire_gid: 原版群的 8 位十六进制标识（``4422a61d``）。
        :param seq: 去重序号，同一发送方内单调递增；原版按
            ``(发送方, gid, seq)`` 去重，**重复的会被静默丢掉**。
        :param text: 正文（GBK 落地由协议层负责）。
        :return: 至少从一个网卡发出去过就是 ``True``。
        """
        wire_gid = (wire_gid or "").strip().lower()
        if not wire_gid or not (text or "").strip():
            return False
        try:
            data = gmsg.build_datagram(
                self.user_name, self.host_name,
                # ★★ 1.8.29：群消息的封套 MAC 也用**真网卡** ``primary_mac()``。
                #   原版按这个 MAC 去成员表里认人：``0xC6`` 成员上报、``0xC8``
                #   退群通知用的都是 ``primary_mac()``，只有群聊消息用群身份串
                #   （首字节被置了本地管理位）⇒ 成员表里**根本没有这个 MAC**。
                #   用户实测的现象就是：群消息能收到，但点发送者名字想开单聊，
                #   原版弹「找不到此用户」（2026-11-14）。
                primary_mac() or self._group_mac,
                wire_gid, int(seq), text,
            )
        except Exception:  # noqa: BLE001 - 组包失败不能把 UI 线程带崩
            log.exception("群消息组包失败 gid=%s", wire_gid)
            return False
        sent = self.transport.send_multicast(data, gmsg.GROUP_MULTICAST_ADDR)
        if not sent:
            reason = "；".join(self.transport.group_socket_errors) or "没有可用网卡"
            self.log(f"群消息没发出去（组播通道未就绪：{reason}）")
        return bool(sent)

    def send_group_image(
        self, wire_gid: str, seq: int, transfer_id: str,
        data: bytes, peer_ips: Iterable[str],
    ) -> tuple[bool, list[str]]:
        """往群里发一张**内嵌图片**（§2.157 / §2.158 / §2.159 / §2.162）。

        ★★ 1.9.19 真机定案：**不许发单播 ``SENDMSG`` 占位**。
        ★★ 1.9.21 真机抓包定案：**分块头第 10 字段必须填群 gid**。

        * v163 的形状「组播 ``0x400023`` 占位 + 单播 ``0xC0`` 分块」——
          原版**不崩**，只是群窗里只画一枚绿色小图片图标、图本体没出来。
        * v164 为了把图画出来，给每个成员补了一条单播 ``SENDMSG`` 占位。
          结果原版在 115ms 后发 ``OPEN_YOU(0x77)``「请打开与我的聊天窗口」
          然后**直接闪退**，全程一条 ``0xC1`` 回执都没有 —— 那条占位被
          当成**单聊消息**，原版去开单聊窗、处理图片占位时崩了。
        * v166 把载荷从 JPEG 换成原版原生 ``LZW!`` DIB，真机**仍只画图标**
          ⇒ 差异不在载荷字节。
        * v167 拿到原版自己发群图的完整原件（``_ref/cap_grpimg_v166``），
          逐字段对出 4 处形状差异，全部按标准答案对齐：

          =================  ======================  ======================
          字段                原版（标准答案）          我们（v166）
          =================  ======================  ======================
          分块头第 10 字段    ``872271e5``（群 gid）   ``00000000``
          第 7~9 字段         ``0|1|0``                ``0|2|0``
          命令字段            ``0x006000C0``           ``0x002000C0``
                              （多 ``ENCRYPTOPT``）
          每块遍数            1 遍、逐块 ~1ms          3 遍、瞬间连发
          =================  ======================  ======================

          第 10 字段是**关联 key**：原版收端靠它把 ``0xC0`` 数据挂到群消息。
          占位 tid 与分块 tid 实测**相等**，所以关联靠的不是 tid，也不靠
          补一条单播 ``SENDMSG`` 占位（占位与首块之间没有任何指示报文）。
       
        :return: ``(群通道是否发出, 收到分块的 IP 列表)``。
        """
        marker = make_marker(transfer_id)
        group_ok = self.send_group_datagram(wire_gid, int(seq), marker)
        if not group_ok:
            # 群通道占位是"群里有没有这一行"的落点。它没发出去，后面两步
            # 发了也只会让对端单聊窗多一条图 —— 直接判失败，如实提示重试。
            self.log(
                f"群图片：群通道占位没发出去（gid={wire_gid} "
                f"传输号 {transfer_id}），占位与分块都不再发送"
            )
            return False, []
        members = list(peer_ips)
        # ★★ 1.9.21 真机原件对齐：分块头第 10 字段 = 群 gid、7~9 = 0|1|0。
        #   单聊通道仍用 split_image() 的默认形状，一个字没动。
        # ★ 1.9.55（§2.209）：**取消 1.9.52 的"补齐到 512 整数倍"**。
        #   那条是"对端按整块拷贝会越界"的推论，实测无效（519 块时载荷本来就
        #   是 512 的整数倍，照样崩）；而原版自己发的群图 `1264197 % 512 = 197`
        #   —— 最后一块就是短的。既然目标是"和原版一模一样"，就不该多补。
        payload_is_jpeg = data[:3] == b"\xff\xd8\xff"
        const_fields = ("0", "2", "0") if payload_is_jpeg else GROUP_CONST_FIELDS
        chunks = split_group_image(
            data, transfer_id, wire_gid, const_fields=const_fields
        )
        # ★★ 1.9.47（§2.200）：载荷**不再补尾 NUL**。原版分块报文 636 字节 =
        #   头 41 + 分隔 NUL 1 + 512 载荷，结尾就是最后一个数据字节；
        #   我们以前多发一个 ``\x00``（637 字节），逐字节对照时这是唯一多出来的。
        payloads = [
            head.encode("ascii") + b"\x00" + blob
            for head, blob in chunks
        ]
        # 原版群图命令字段实测 0x006000C0 = SENDIMAGE | FILEATTACHOPT |
        # ENCRYPTOPT。这个位不代表载荷加密（拼回的整图是明文 LZW!，
        # CRC 与 DIB 头都对得上），但对端分派表会看它。
        group_cmd = (
            int(Command.SENDIMAGE)
            | int(Option.FILEATTACHOPT)
            | int(Option.ENCRYPTOPT)
        )
        # ★★ 1.9.47（§2.200）：分块用**群封套**发（8 段 ``#`` + 发送方 MAC +
        #   能力段 ``262272``），与原版自己发的 58 条分块逐字节同形。
        #   以前这里走 ``_build`` + ``_wire_with_raw_extra``，是**单聊封套**
        #   （``ver:pktno:nick:host:cmd:``，能力段 ``128``）—— 原版只把占位认成
        #   图片（绿色小图标），分块一个都不归位，就是这个差别造成的。
        #   明文、不加密：原版分块封套第 6 段（密文长度）实测为 0。
        img_mac = primary_mac() or self._group_mac
        reached: list[str] = []
        # ★ 1.9.43（§2.195）：**外层是块、内层是人**。以前反过来（按人循环
        #   再把所有块喷完），等待时间要乘以成员数；改成按块推进后，一块发给
        #   所有人，只等一次 —— 3 人 × 36 块从 23 秒降到 7.8 秒，每人收到的
        #   块顺序和间隔跟原版一致。
        # ★ 1.9.19：这里**曾经**补过一条单播 SENDMSG 占位（v164），真机把原版
        #   打崩了，已整段删除。1.9.21 抓包又确认：原版占位与首块之间没有任何
        #   指示报文，别再补。
        ok_count = {ip: 0 for ip in members}
        total = len(payloads)
        # ★★ 1.9.48（§2.201）：分块**出口通道**可切换。
        #
        #   ★ 1.9.49（§2.202）真机定案：**默认改成 ``mcast``**。
        #   1.9.48 用 ``both`` 两条都发，用户 2026-12-01 23:15 那张图**原版终于
        #   显示出来了** —— 而在此之前"只发单播"从 v163 到 1.9.47 一次都没显示过。
        #   也就是说让图出来的就是组播那条；单播副本可以摘掉（少一半流量，
        #   222 块的图从 4 份/块降到 1 份/块）。
        #   群文字本来就走 226.81.9.8，能收文字的成员必然能收组播。
        #
        #   `LINX_GRPIMG_CH`：``mcast``（默认）/ ``both`` / ``uni``。留 ``both``/``uni``
        #   只为排查（例如怀疑某成员跨网段收不到组播）。
        channel = (os.environ.get("LINX_GRPIMG_CH") or "uni").strip().lower()
        use_uni = channel not in ("mcast", "multicast")
        use_mcast = channel not in ("uni", "unicast")
        self.log(
            f"群图片：{total} 块 × {len(members)} 人，按原版节奏 "
            f"{int(GROUP_IMAGE_PACE * 1000)}ms/块发送，约 "
            f"{total * GROUP_IMAGE_PACE * 1000:.0f} 毫秒…"
            f"（出口={channel}）"
        )
        mcast_ok = 0
        for index, payload in enumerate(payloads):
            datagram = gmsg.build_datagram(
                self.user_name, self.host_name, img_mac,
                wire_gid, 0, "",
                command=group_cmd,
                plain_override=payload,
                encrypt=False,
                flag=GROUP_IMAGE_FLAG,
            )
            for _ in range(max(1, GROUP_IMAGE_REPEAT)):
                for ip in members:
                    if use_uni and self._send_to(ip, datagram):
                        ok_count[ip] += 1
                if use_mcast and self.transport.send_multicast(
                    datagram, gmsg.GROUP_MULTICAST_ADDR
                ):
                    mcast_ok += 1
            # 最后一块之后不用再等
            if GROUP_IMAGE_PACE and index + 1 < total:
                time.sleep(GROUP_IMAGE_PACE)
        if use_mcast and mcast_ok:
            # 组播是"发到组里"，成一份就算整个群的成员都收到了
            for ip in members:
                ok_count[ip] = max(ok_count[ip], mcast_ok)
        reached = [ip for ip in members if ok_count[ip]]
        self.log(
            f"群图片：占位已组播 {len(data)} 字节 / {len(chunks)} 块 "
            f"× {GROUP_IMAGE_REPEAT} 遍 → {len(reached)} 人（传输号 {transfer_id}，"
            f"单播端口 {[self.peer_port(ip) for ip in members]}，"
            f"命令=0x{group_cmd:08X}）"
        )
        # 诊断留痕：下一轮真机可直接拿这三行和原版原件做 byte diff。
        self.log(
            f"群图片形状：占位标记={marker!r} 首块头={chunks[0][0]!r} "
            f"命令=0x{group_cmd:08X} 数据头16字节={data[:16].hex()}"
        )
        return True, reached

    def send_group_leave(
        self, wire_gid: str, seq: int, *, ip: str = "", multicast: bool = True,
        leaver_name: str = "", leaver_host: str = "", leaver_mac: str = "",
    ) -> bool:
        """广播一条**群成员退群通知**（原版 ``0xC8``，§2.97 / §2.106）。

        正文 ``(主机名)(MAC) 离开了此群.``，和群文本同一套封套与
        ``QUNMSGMARK#<gid>_<seq>#`` 头，但**不带字体标记**（``font_mark=""``）。

        ★ 自检依据：拿 ``gid=ee13fa0e / seq=30108790 / host=PC-PEER /
        MAC=1A1B1C1D1E1F`` 构包，封套第 6 段 = **80**，与 2026-11-07 抓到的原版
        样本完全一致（同一条样本的明文也逐字相同）—— 长度对上说明明文形状
        没多余字段，这是"构包对不对"最硬的旁证。

        ★ 未实测的是**对端是否受理**：原版收到后应该在群消息区打一行
        "xxx 离开了此群"并把成员表里那个人摘掉。这一步只能真机验。

        ★★ 1.8.20：发送方 MAC 用 ``primary_mac()``（**真网卡**），
        与 :meth:`send_group_presence` 完全一致 —— 依据是原版那条 160 字节样本
        （``dist_v113/FeiQ-Py/unknown_cmd/raw/0013_..._cmd00C8_160B.bin``）：

        * 封套第 3 段 = ``1A1B1C1D1E1F``
        * 明文          = ``(PC-PEER)(1A1B1C1D1E1F) 离开了此群.``

        两处 MAC **逐字节相同**，说明"离开的那个人"就是这条报文的身份本身。
        1.8.19 这里用的是 ``self._group_mac``（群身份串，首字节置了本地管理位），
        而 ``0xC6`` 成员上报用的是真网卡 MAC ⇒ **成员表里根本没有这个 MAC**，
        对端很自然会把这条通知当成陌生人发的而丢掉（用户实测"没反应"）。
        """
        wire_gid = (wire_gid or "").strip().lower()
        if len(wire_gid) != 8:
            return False
        # ★ 1.9.70（§2.224）：退群通知的身份必须是**离开的那个人** ——
        #   "把谁移出群"和"我自己退群"是同一个 0xC8，区别只在正文和封套里的
        #   host/MAC。原版样本两处 MAC 逐字节相同（§2.106），所以这里三处
        #   （封套名/host、封套 MAC、正文）全部换成被移出者的信息。
        mac = (leaver_mac or primary_mac()).strip().upper()
        host = (leaver_host or self.host_name).strip() or self.host_name
        who = (leaver_name or self.user_name).strip() or self.user_name
        body = gmsg.build_leave_text(host, mac)
        try:
            data = gmsg.build_datagram(
                who, host, mac,
                wire_gid, int(seq), body,
                command=gmsg.CMD_GROUP_LEAVE, font_mark="",
            )
        except Exception:                   # noqa: BLE001
            log.exception("退群通知组包失败 gid=%s", wire_gid)
            return False
        sent = False
        if multicast:
            try:
                sent = bool(
                    self.transport.send_multicast(data, gmsg.GROUP_MULTICAST_ADDR)
                )
            except Exception:               # noqa: BLE001
                log.exception("退群通知组播失败")
        if ip:
            sent = bool(self._send_to(ip, data)) or sent
        return sent

    def forget_group_seq(self) -> None:
        """清空去重表（换群/重连时用，不需要精确）。"""
        with self._group_seen_lock:
            self._group_seen.clear()

    def send_group_invite(
        self,
        ip: str,
        wire_gid: str,
        seq: int,
        name: str,
        owner_mac: str = "",
        *,
        full: bool = False,
        template: Optional[bytes] = None,
        members: Iterable[str] = (),
    ) -> bool:
        """给 ``ip`` 发一条**加群邀请**（原版 ``0xC5`` / ``0xC9``，§2.90）。

        点对点 UDP（和群消息的组播不是一条路），一条报文就够 —— 原版自己
        会每 4 秒重发 10 次，我们**不模仿重发**：丢一份就再点一次按钮，
        比在后台偷偷重发 40 秒好排查。

        :param owner_mac: 载荷里写的群主 MAC。**必须等于发送方身份**
            （``sender_mac``），否则在对端眼里是冒充群主 —— 旧实验五次全被
            丢就是这个原因（§2.90）。留空则用本机群身份。
        :param template: 群资料模板，见 :func:`linx.protocol.group_invite.build_invite`。
        :param members: 成员表（只有 ``full=True`` 的 ``C9`` 会写进去）。填的是
            **对端认得的真 MAC**（``primary_mac()``），不是群身份串 —— 群身份首字节
            置了本地管理位，和它的好友列表对不上。

        :return: 发出去了就是 ``True``（不代表对端受理 —— 那要看它有没有弹框）。
        """
        wire_gid = (wire_gid or "").strip().lower()
        if not wire_gid or not ip:
            return False
        # ★★ 1.8.22：发送方 / 群主 MAC 都改成**真网卡** ``primary_mac()``。
        #
        #   原来用 ``self._group_mac``（群身份串，首字节被置了本地管理位：
        #   ``70 70 FC …`` → ``72 70 FC …``）。这个 MAC **只在本版内部自洽**，
        #   在原版的好友列表里根本不存在 —— 它收到邀请后要先按 MAC 认出
        #   "是谁在邀请我"，认不出就把整条静默丢掉，界面上什么都不弹。
        #
        #   同一条判据已经修好过两次：``0xC8`` 退群（1.8.20）和 ``0xC6``
        #   成员上报（§2.90 ⑦）都是换成 ``primary_mac()`` 才通的。邀请这条路
        #   一直漏着，因为"建新群"能成（新群水位为 0，且群会真的建出来），
        #   只有"重新邀请一个退过群的人"才暴露 —— 用户就是这么发现的。
        sender = primary_mac() or self._group_mac
        owner = (owner_mac or "").strip().upper() or sender
        # ``C9`` 的密文头固定 32 字节，装了 ``QUNMSGMARK#`` 前缀后只剩 9 位给 seq。
        # 开机超过 11.5 天时 ``GetTickCount`` 是 10 位，会撑爆定长头（组包时直接
        # 抛 ValueError），所以这里按 10^9 取模 —— 邀请的 seq 不参与群水位，
        # 不要求单调（§2.90）。
        useq = int(seq) % 1000000000 if full else int(seq)
        try:
            data = ginv.build_invite_datagram(
                self.user_name, self.host_name, sender,
                wire_gid, useq, name or "", owner,
                full=full, template=template, members=members,
            )
        except Exception:  # noqa: BLE001 - 组包失败不能把 UI 线程带崩
            log.exception("加群邀请组包失败 gid=%s", wire_gid)
            return False
        ok = self._send_to(ip, data)
        # 日志带 cmd / seq / 发送方 MAC：这三样决定了对方会不会受理。
        # 用户报"邀请发出去对方没反应"时，把这一行和原版那边的时间对一下，
        # 至少能排除"我们根本没发/发错形状"。
        kind = "C9" if full else "C5"
        if not ok:
            self.log(f"加群邀请没发出去（{ip}，{kind}，{len(data)} 字节）")
        else:
            self.log(
                f"已向 {ip} 发加群邀请（群 {name} / {wire_gid}，{kind}，"
                f"seq={useq}，MAC={sender}，{len(data)} 字节）"
            )
        return ok

    def send_group_presence(
        self, wire_gid: str, seq: int, ip: str = "", *, multicast: bool = False
    ) -> bool:
        """广播一次"我在这个群里"（原版 ``0xC6`` = 198，§2.90 ⑪）。

        这是**让原版群窗口显示我们**的关键：只发 ``C5``/``C9`` 群资料时对方
        一直 ``成员列表(1/1)``，补上这一条立刻变 ``2/2``（2026-11-06 双原版 A/B
        实测）。原版自己每 5 秒一轮，所以引擎要周期性调用。

        :param ip: 非空时点对点单播一份；空则只发组播。
        :param multicast: 同时往 ``226.81.9.8`` 发一份（跨网段/未知对端时必需）。
        :return: 至少发出去一份就是 ``True``。

        ★ 发送方 MAC 用 ``primary_mac()``（**真网卡**），不是 ``self._group_mac``
        —— 群身份首字节置了本地管理位，原版好友列表里对不上（§2.90 ⑦）。
        """
        wire_gid = (wire_gid or "").strip().lower()
        if len(wire_gid) != 8:
            return False
        try:
            data = ginv.build_presence_datagram(
                self.user_name, self.host_name, primary_mac(),
                wire_gid, int(seq),
            )
        except Exception:  # noqa: BLE001 - 组包失败不能把收发线程带崩
            log.exception("群成员上报表组包失败 gid=%s", wire_gid)
            return False
        sent = False
        if ip:
            sent = self._send_to(ip, data) or sent
        if multicast:
            try:
                sent = bool(self.transport.send_multicast(
                    data, gmsg.GROUP_MULTICAST_ADDR
                )) or sent
            except Exception:  # noqa: BLE001
                log.exception("群成员上报表组播失败 gid=%s", wire_gid)
        return sent

    # ---- 群共享清单（1.8.7，§2.93）------------------------------------

    def last_share_request_payload(self, ip: str) -> bytes:
        """对端最近一次 ``0x9A`` 的原始载荷（没有就返回空字节）。§2.123。"""
        return self._share_req_payload.get((ip or "").strip(), b"")

    def foreign_share_request_payload(self, exclude_ip: str) -> bytes:
        """借一条**别的原版**的 ``0x9A`` 载荷，用来重放给 ``exclude_ip``。

        ★★ 1.8.38（§2.126）真机对照实验（``tools/_9a_diff_probe.py``）：
        静默基线 0 回包；把原版 B 的载荷发给 A ⇒ 5/5 回 ``0xCC``；
        换成我们自己加密的载荷 ⇒ 0/5；把 A 自己发的载荷发回给 A ⇒ 0/5。
        所以重放必须用**排除目标机**的第三方载荷；只有一台原版在线时
        宁可不发（发了也没用，还会在日志里制造假线索）。
        """
        skip = (exclude_ip or "").strip()
        for ip, payload in reversed(list(self._share_req_payload.items())):
            if ip != skip and payload:
                return payload
        return b""

    def recent_group_peer_ips(self, seconds: float = 300.0) -> list[str]:
        """最近 ``seconds`` 秒内有过群报文往来的对端 IP（§2.126）。

        用来补群成员表里过期的静态 IP；本机地址由调用方按 ``_local_ips`` 过滤。
        """
        now = time.monotonic()
        return [ip for ip, at in self._group_active_ips.items()
                if now - at <= seconds]

    def _replay_share_request_now(self, ip: str, payload: bytes) -> None:
        """收到对端 ``0x9A`` 的**同一瞬间**回一条重放（§2.124）。

        单播、不组播、1 秒节流：只借它正在问清单的那个时间窗口，
        不制造额外噪声。日志里单列「即时重放」方便判读。
        """
        if not payload or not ip:
            return
        now = time.monotonic()
        if now - self._share_replay_at.get(ip, 0.0) < 1.0:
            return
        self._share_replay_at[ip] = now
        try:
            data = gmsg.build_share_request_replay(
                self.user_name, self.host_name,
                primary_mac() or self._group_mac, payload,
            )
        except Exception:                       # noqa: BLE001
            log.exception("群共享即时重放组包失败")
            return
        if not data:
            return
        self._group_wait_until = max(self._group_wait_until, now + 8.0)
        ok = bool(self._send_to(ip, data))
        self.log(
            f"群共享报文【发】0x9A 即时重放 {len(payload)} 字节 → {ip} "
            f"{len(data)} 字节{'（发送失败）' if not ok else ''}"
        )

    def send_group_share_request(
        self, wire_gid: str, seq: int, ip: str = "", *,
        multicast: bool = True, plain: bool = False, tail: bytes = b"",
        replay: bytes = b"", replay_kind: str = "回声重放",
    ) -> bool:
        """打开「群共享文件」窗 / 点「刷新」：请群里各人报一下共享了什么。

        原版 ``FUN_007ff090`` 打开窗口时发的是 ``0x9A``、明文只有
        ``QUNMSGMARK#<gid>_<seq>#``（**没有清单**）—— 它是在**请求**清单。
        我们照这个形状发，同时给已知成员单播一份、给组播发一份。

        :param plain: ``True`` ⇒ 发**不加密**的那种（Ver 段第 6 字段写 0）。
            ★ 1.8.29：我们过去只发加密版。``0x9B`` 已经实证**根本不加密**
            （§2.116），而 §2.115 的反汇编里原版解 ``0x9A`` 用的是
            ``pkt+0xe4`` + 长度 ``payload_len - 1`` 这套对不上的东西 ——
            它解不开时**不报错、直接丢**。既然"加密"这条一直没有任何回包证据，
            就两种都发一遍（调用方负责去重），让能通的那条通。
        :param replay_kind: 只作用于**网线日志文案**（1.8.39，§2.127）。
            ``回声重放`` = 借第三方原版的 ``0x9A``；``内置凭证`` = 发抓包实证的
            :data:`group_message.ORIGINAL_SHARE_REQ_CREDENTIAL`。两者组包形状
            完全一样，只是来源不同，日志里必须能分开判读。
        """
        wire_gid = (wire_gid or "").strip().lower()
        if len(wire_gid) != 8:
            return False
        # ★ 1.8.35（§2.123）：**回声重放**优先。``replay`` 是对端自己那条 0x9A 的
        #   未解密载荷，原样装进我们的头发回去 —— 它的密钥它自己知道，解得开。
        #   这条能通，下面那三种"猜密钥"的形态就只是陪跑。
        if replay:
            try:
                data = gmsg.build_share_request_replay(
                    self.user_name, self.host_name,
                    primary_mac() or self._group_mac, replay,
                )
            except Exception:               # noqa: BLE001
                log.exception("群共享回声重放组包失败 gid=%s", wire_gid)
                data = b""
            if data:
                # ★ 1.8.39：``replay_kind`` 只改日志文案，组包形状不变 ——
                #   「内置凭证」和「回声重放」必须能在 linx.log 里分开判读。
                return self._send_group_share(
                    data, ip, multicast,
                    f"0x9A {replay_kind} {len(replay)} 字节 gid={wire_gid}",
                )
        try:
            data = gmsg.build_group_share_datagram(
                # ★ 1.8.29：和其他群通道一致，发送方 MAC 用**真网卡**。
                #   原版按 MAC 在成员表里认人（§2.116 三组对照），陌生 MAC
                #   会被整条丢掉 —— 请求被丢就是"复刻版永远看不到原版清单"。
                self.user_name, self.host_name,
                primary_mac() or self._group_mac,
                wire_gid, int(seq), request=True, encrypt=not plain,
            )
        except Exception:                   # noqa: BLE001
            log.exception("群共享请求组包失败 gid=%s", wire_gid)
            return False
        if tail:
            # ★ 1.8.32：原版自己发的 0x9A 是 **33 字节实际 / 32 字节声明**（§2.115），
            #   解密长度取的是"收到长度 - 1"还是"声明长度 - 1"我们从没验证过。
            #   这条变体就是照它原样发：密文 32 + 1 个尾巴字节，声明仍写 32。
            data += bytes(tail)
        return self._send_group_share(
            data, ip, multicast,
            f"0x9A {'明文' if plain else '加密'}{'+尾字节' if tail else ''} "
            f"gid={wire_gid} seq={seq}",
        )

    def send_group_share_list(
        self, wire_gid: str, seq: int, entries: list[dict],
        ip: str = "", *, multicast: bool = True,
    ) -> bool:
        """把**本机在这个群里共享的条目**答回去（``0x9B``，§2.103）。

        ``entries`` 用 :func:`group_panels.group_share_entries` 那套 7 键形状。

        ★ 1.8.15 纠正：应答命令号是 **``0x9B``（不是 ``0xAC``）**，明文是
        ``<gid 8位十六进制>**<清单正文>``，**没有** ``QUNMSGMARK`` 头。
        反汇编取证：``0x9A`` 的处理器在 ``0x6fd776`` 直接 ``push 0x9b`` 交给
        ``FUN_0085afa0``，载荷由 ``wsprintfW(buf, L"%08x**%s", gid, 清单)`` 拼。
        我们过去发 ``0xAC``，原版根本不会把它当成答复 —— 这是"群共享两版不通"
        的最后一层原因。
        """
        wire_gid = (wire_gid or "").strip().lower()
        if len(wire_gid) != 8:
            return False
        # ★★ 2026-11-14 实测（§2.116）：封套 MAC 必须是对端**认得的群成员 MAC**。
        #   原版收到 0x9B 后按封套 MAC 去成员表里找人，查不到就整条丢掉 ——
        #   三组对照（同一份载荷、只换 MAC）：
        #
        #   ==============  ==========================  ================
        #   封套 MAC        原版侧                    结果
        #   ==============  ==========================  ================
        #   ``AA0B0C0D0E0F``  谁也不是                  列表纹丝不动
        #   ``0F0E0D0C0B0A``  虚机原版（真成员）        两行都出来了
        #   ``A1B2C3D4E5F6``  本机真网卡（自己）        两行都出来了
        #   ==============  ==========================  ================
        #
        #   所以这里不能用 ``self._group_mac``（首字节置了本地管理位，原版
        #   成员表里没有这个人）—— 那正是"格式全对、原版就是不显示"的原因。
        #   成员表里的我们是 ``primary_mac()``（``0xC6`` 上报走的就是它）。
        #
        #   ⚠ 代价：0x9B 的封套 MAC 同时也是**加密密钥**，但这条是明文
        #   （Ver 段第 6 字段 = 0），不需要密钥，所以换成真网卡 MAC 没有副作用。
        sender_mac = (primary_mac() or self._group_mac)
        try:
            data = gmsg.build_group_share_datagram(
                self.user_name, self.host_name, sender_mac,
                wire_gid, int(seq), entries or [], answer=True,
            )
        except Exception:                   # noqa: BLE001
            log.exception("群共享清单组包失败 gid=%s", wire_gid)
            return False
        return self._send_group_share(
            data, ip, multicast,
            f"0x9B gid={wire_gid} seq={seq} {len(entries or [])} 条",
        )

    def send_group_share_download(
        self, wire_gid: str, seq: int, ip: str, item_seq: int, mtime,
    ) -> bool:
        """点「下载」：发 ``0x9C`` **点名**要那一份（单播给共享方，§2.117）。

        ★ 载荷只有 ``<gid>**<序号>_<时:分>``，**没有文件名** —— 序号才是下载
          句柄，所以必须把清单里那个序号原样带回去（``0x9B`` 解析时专门留了
          ``seq`` 字段，见 :func:`group_message.parse_share_items`）。

        ★ 封套 MAC 用 ``primary_mac()``：原版按 MAC 认群成员（§2.116 三组对照
          证明陌生 MAC 会被整条丢掉）。

        ★ 对端收到后回的是**普通文件邀约**（``SENDMSG|FILEATTACHOPT``），
          数据面走现成的接收流程 —— 这里既不用等应答，也没有额外握手。
        """
        wire_gid = (wire_gid or "").strip().lower()
        if len(wire_gid) != 8 or not ip:
            return False
        try:
            data = gmsg.build_group_share_download_datagram(
                self.user_name, self.host_name,
                primary_mac() or self._group_mac,
                wire_gid, int(seq), int(item_seq), mtime,
            )
        except Exception:                   # noqa: BLE001
            log.exception("群共享下载请求组包失败 gid=%s 序号=%s", wire_gid, item_seq)
            return False
        ok = bool(self._send_to(ip, data))
        self.log(
            f"群共享报文【发】0x9C → {ip}{'' if ok else '(失败)'} "
            f"{len(data)} 字节 序号={item_seq}"
        )
        return ok

    def _send_group_share(
        self, data: bytes, ip: str, multicast: bool, label: str = "",
    ) -> bool:
        """发一条群共享报文，并**每条都留一行网线日志**。

        ★ 1.8.30：以前这里一声不吭。用户按我说的去翻 ``linx.log`` 想确认
          "0x9A 到底发出去没有"，日志里只有 ``0x94`` —— 因为只有那条有日志。
          查协议的时候，"发了什么、发给谁、成功没有"必须能对上账。
        """
        # 打开"等待期"：用户点一次刷新，接下来 8 秒内收到的群报文全部留痕。
        self._group_wait_until = max(self._group_wait_until, time.monotonic() + 8.0)
        sent = False
        where: list[str] = []
        if ip:
            ok = bool(self._send_to(ip, data))
            sent = sent or ok
            where.append(ip if ok else f"{ip}(失败)")
        if multicast:
            try:
                n = int(self.transport.send_multicast(
                    data, gmsg.GROUP_MULTICAST_ADDR
                ) or 0)
            except Exception:               # noqa: BLE001
                log.exception("群共享报文组播失败")
                n = 0
            sent = sent or n > 0
            where.append(f"组播×{n}")
        # ★ 1.8.38（§2.126）：把报文号 ``pkt`` 也写进日志。1.8.37 那轮为了判
        #   "号是不是 Unix 秒量级"，日志里只有 seq、看不到 pkt，最后只能反汇编
        #   exe 里的字节码才查清楚 —— 这种取证以后必须一眼可读。
        pkt_no = ""
        try:
            parts = data.split(b"#", 7)
            if len(parts) == 8:
                fields = parts[7].split(b":", 5)
                if len(fields) == 6:
                    pkt_no = " pkt=" + fields[1].decode("ascii", "replace")
        except Exception:                   # noqa: BLE001
            pass
        self.log(
            f"群共享报文【发】{label or '?'} → "
            f"{'、'.join(where) or '（无目标）'} {len(data)} 字节{pkt_no}"
        )
        return sent

    def send_share_request(self, peer: Peer, path: str = "") -> None:
        """请求对方的共享文件清单（``SHARELISTREQ``）。

        :param path: 空 = 要根清单（对端回它共享的那**一条**目录）；
            非空 = 要那个目录的下一层（``soft\\sub`` 这种相对路径）。
            老版本不认这个附加段 —— 它只发空串，也只回根清单。
        """
        if peer is None:
            return
        p = self._build(
            Command.SHARELISTREQ,
            sender_name=self.user_name,
            sender_host=self.host_name,
            extra=str(path or ""),
            peer_ip=peer.ip,
        )
        self._send_to(peer.ip, self._wire(p, peer.ip))

    def send_share_list(self, peer: Peer, entries: list) -> None:
        """应答共享清单（``SHARELISTANS``）。"""
        if peer is None:
            return
        p = self._build(
            Command.SHARELISTANS,
            sender_name=self.user_name,
            sender_host=self.host_name,
            extra=share_io.encode_list(entries),
            peer_ip=peer.ip,
        )
        self._send_to(peer.ip, self._wire(p, peer.ip))

    def send_share_list_error(self, peer: Peer, code: str) -> None:
        """本版通道回"要密码"（``SHARELISTANS`` + JSON 错误包）。"""
        if peer is None:
            return
        p = self._build(
            Command.SHARELISTANS,
            sender_name=self.user_name,
            sender_host=self.host_name,
            extra=share_io.encode_list_error(code),
            peer_ip=peer.ip,
        )
        self._send_to(peer.ip, self._wire(p, peer.ip))

    def send_share_get(self, peer: Peer, name: str, rel_path: str = "") -> None:
        """请求下载共享里的某个文件（``SHAREGET``）。

        ``rel_path`` = 这个文件所在目录**相对共享根**的路径（在根上时为空）。
        共享改成"一条目录、双击进去"之后，根层只认名字是找不到子目录里的
        文件的 —— 必须把路径一起带过去（见 ``share_io.encode_get``）。
        """
        p = self._build(
            Command.SHAREGET,
            sender_name=self.user_name,
            sender_host=self.host_name,
            extra=share_io.encode_get(name, rel_path),
            peer_ip=peer.ip,
        )
        self._send_to(peer.ip, self._wire(p, peer.ip))

    # ---- 原版飞秋的「文件共享」（§2.84）----

    def send_orig_share_request(
        self, peer: Peer, *, public: bool = True, extra: str = ""
    ) -> None:
        """向原版飞秋要共享列表。

        :param public: ``True`` 走 ``SHARE_PUB_REQ(0x94)``（公开列表，谁都能问）；
            ``False`` 走 ``SHARE_LIST_REQ(0x90)``（走密码那套 —— 对方设了共享
            密码时只有这一路会回 ``Error:Input Password!``，据此弹密码框）。
        :param extra: 附加段。★ 当前**没有调用者会传它** —— 1.6.9 曾用它把密码
            捎在 ``0x90`` 上（"不知道原版认哪条，两种形状都发"），1.7.1 反汇编
            定案后删掉了那条：原版只认 ``0x92``，而且多发一条空密码的 ``0x90``
            会被它判成"密码不对"（§2.84 ⑮）。参数留着是为了不改公开签名。
        """
        if peer is None:
            return
        cmd = Command.SHARE_PUB_REQ if public else Command.SHARE_LIST_REQ
        p = self._build(
            cmd,
            sender_name=self.user_name,
            sender_host=self.host_name,
            extra=str(extra or ""),
            peer_ip=peer.ip,
        )
        self._send_share(peer, p, str(extra or ""))

    def send_share_password(self, peer: Peer, password: str) -> None:
        """把共享密码交给对方（``SHARE_PWD``，附加段是**加扰后**的密码）。

        ★★ 1.7.5：**密码在线上是逐字节 ``^0x7F`` 的**，不是明文。
        这是本项目最贵的一个坑，三次改版都在绕它：

        * 1.7.3 发现"附加段要以 ``\\x00`` 收尾"—— 对的，但只是形状；
        * 1.7.4 由"我们当服务器、原版来输密码"这条反向链路实测出
          **用户输 ``22`` → 线上 ``4d 4d``（"MM"）**，``0x32 ^ 0x7F = 0x4D``；
          再对上"那台共享端密码是两个空格 → 线上 ``5f 5f``"，
          ``0x20 ^ 0x7F = 0x5F`` —— 两个样本四个字节全中（§2.86 ⑲）。
        * 所以此前我们发 ``20 20``、对端比的是 ``5f 5f``，**永远不可能相等**；
          用户看到的"密码就是两个空格"从来没错，错的是我们不懂加扰，
          于是把 ``__`` 误读成"对方的密码是下划线"。

        加扰细节见 :func:`linx.model.share_proto.mask_password`。
        """
        if peer is None:
            return
        # 加扰后可能不是合法 GBK ⇒ 只能走"原始字节"那条序列化路径，
        # 不能用 packet.extra（那条路会先解码成 str 再编回去，字节会坏）。
        raw_extra = share_proto.mask_password(password)
        p = self._build(
            Command.SHARE_PWD,
            sender_name=self.user_name,
            sender_host=self.host_name,
            extra="",
            peer_ip=peer.ip,
        )
        self._send_share(
            peer, p, f"<masked {len(password)} 字符>", raw_extra=raw_extra
        )

    def send_share_answer(
        self,
        peer: Peer,
        payload: str,
        *,
        public: bool = True,
        command: Optional[int] = None,
    ) -> None:
        """应答对方要的共享列表 —— ``payload`` 是**整个报文**的附加段。

        ★★ 1.9.2（§2.138）：**一次调用 = 一整层清单**，条目之间用 ``||``
        串在同一个载荷里（见 :func:`linx.model.share_proto.encode_answers`）。

        1.6.3 就量到"原版把所有条目塞进同一个报文"，但当时我们选了
        "一条条目一个报文"，理由是"原版两种都认"—— 那个结论只在**根清单
        只有 1 条**的情况下验过，等于没验证。1.9.1 用户实测把真相逼出来了：
        原版进我们的共享目录，159 项只显示**最后一项** —— 它把每个
        ``0x99`` 报文当成"这个目录的完整清单"，一条一个报文就是覆盖 N 次。

        :param payload: 条目串（:func:`share_proto.encode_answers` 的产物，
            **可以含多条**）或错误串（``encode_error``）。
        :param command: 指定应答命令号。``None`` = 按 ``public`` 选（``0x95`` /
            ``0x91``）。**进目录的应答必须显式给**：``0x96`` 用 ``0x95`` 回、
            ``0x98`` 用 ``0x99`` 回（§2.136 实测），reply 形状跟 request 形状走。
        """
        if peer is None:
            return
        # 末尾那个 ``\x00``：原版条目串都带，我们照发。它只是个终止符，
        # 对端解析时会被 strip 掉（`decode_entry` 两侧都去 NUL）。
        text = str(payload or "") + "\x00"
        if command is not None:
            cmd = Command(int(command))
        else:
            cmd = Command.SHARE_PUB_ANS if public else Command.SHARE_LIST_ANS
        p = self._build(
            cmd,
            sender_name=self.user_name,
            sender_host=self.host_name,
            extra=text,
            peer_ip=peer.ip,
        )
        self._send_share(peer, p, text)

    def _send_share(
        self,
        peer: Peer,
        packet,
        extra: str,
        raw_extra: Optional[bytes] = None,
    ) -> None:
        """发一条共享命令，并把**原文 hex** 记进日志（1.7.1）。

        为什么值得专门记：用户报「访问原版的加密共享，输对密码仍说不对」，
        而单看代码/单看我们发出的字段都挑不出毛病 —— 只有把**我们发的**和
        **对方回的**两条原文摆在一起，才能判断是"形状不对"还是"对方认的另一
        回事"。这一行不会有性能影响（一次要清单最多几条）。

        :param raw_extra: 非 ``None`` 时附加段用**原始字节**（密码是加扰过的，
            见 :func:`linx.model.share_proto.mask_password`），不走 str 编解码。
        """
        if raw_extra is None:
            raw = self._wire(packet, peer.ip)
            detail = f"extra={extra!r} 原文={raw.hex()}"
        else:
            # 密码报文：线上字节是 XOR 0x7F 的，原文 hex 等于明文密码，不能落日志
            raw = self._wire_with_raw_extra(packet, raw_extra, peer.ip)
            detail = f"（密码报文，{len(raw)} 字节，内容不记）"
        self.log(
            f"共享报文【发】cmd=0x{int(packet.command_id):02X} @{peer.ip} {detail}"
        )
        self._send_to(peer.ip, raw)

    def send_share_download(
        self, peer: Peer, index: int, hhmm: str = ""
    ) -> None:
        """向原版飞秋要共享清单里的**某一项**（``SHARE_DOWNLOAD_REQ(0x93)``）。

        载荷是 ``序号_HH:MM``（实测样本 ``0_15:57``，§2.84）。序号是我们
        **上次收清单时它给的序号**，时间是该条目的修改时间 —— 两个一起给，
        是为了让对端在序号错位时还能对得上号。

        发出去就结束了：原版**不会回"同意/拒绝"**，它直接发文件邀约
        （``SENDMSG|FILEATTACHOPT``），我们再反向连回去收 —— IPMSG 的
        push 模型，§2.46。
        """
        if peer is None:
            return
        # 没时间就只发序号：宁可少给一段（对端按序号取），也不要发个空段
        # 让它拆出个 "" 来 —— 原版对 `0_` 这种尾巴是不认的。
        payload = f"{int(index)}_{hhmm}" if hhmm else str(int(index))
        p = self._build(
            Command.SHARE_DOWNLOAD_REQ,
            sender_name=self.user_name,
            sender_host=self.host_name,
            extra=payload,
            peer_ip=peer.ip,
        )
        self._send_to(peer.ip, self._wire(p, peer.ip))

    def send_share_open_dir(
        self, peer: Peer, index: int, hhmm: str = "", rel_path: str = ""
    ) -> None:
        """请原版飞秋打开共享清单里的**某个目录**（``0x98``，§2.136）。

        载荷是 ``序号::HH:MM::\\相对路径``（实测样本 ``1::15:57::\\subdir``，
        ``7::17:14::\\PerfLogs``）。**三段都要给**：这条命令比 ``0x93`` 多一个
        路径段，少一段对端就拆不出来。路径带前导反斜杠是原版的写法，照抄。

        ★ 命令号用 ``0x98`` 而不是 ``0x96``：2026-11-19 从临时端口对原版做了
        对照实验，**两条都能拿到清单**，但应答号不同 —— ``0x98`` 回 ``0x99``、
        ``0x96`` 回 ``0x95``。``0x98`` 是原版界面自己发的那个，我们跟着它走。
        """
        if peer is None:
            return
        path = str(rel_path or "").replace("/", "\\").lstrip("\\")
        payload = f"{int(index)}::{hhmm}::\\{path}"
        p = self._build(
            Command.SHARE_OPEN_DIR_PUB_REQ,
            sender_name=self.user_name,
            sender_host=self.host_name,
            extra=payload,
            peer_ip=peer.ip,
        )
        self._send_to(peer.ip, self._wire(p, peer.ip))

    def send_typing(self, peer: Peer, typing: bool) -> None:
        """发送"正在输入"状态（飞秋私有命令 0x79 / 0x7A）。

        节流：同一状态 1 秒内只发一次，避免刷屏。
        """
        cmd = Command.SENDINPUTING if typing else Command.SENDINPUTEND
        key = (peer.ip, typing)
        last = getattr(self, "_typing_sent", {}).get(key, 0.0)
        now = time.time()
        if now - last < 1.0:
            return
        if not hasattr(self, "_typing_sent"):
            self._typing_sent: dict[tuple[str, bool], float] = {}
        self._typing_sent[key] = now

        p = self._build(
            cmd,
            sender_name=self.user_name,
            sender_host=self.host_name,
            peer_ip=peer.ip,
        )
        self._send_to(peer.ip, self._wire(p, peer.ip))

    def sweep_ack_timeouts(self, timeout: float = ACK_TIMEOUT_SECONDS) -> list[Message]:
        """把超过 ``timeout`` 仍未收到 ``RECVMSG`` 的消息判为发送失败。

        为什么需要它：UDP 是无连接的，``sendto`` 成功只说明数据报交给了内核，
        不代表对方真的收到。对方**悄悄掉线**（拔网线 / 断电 / 被防火墙拦，
        没有发 ``BR_EXIT``）时，消息会永远停在"已发送"。
        原版飞秋在这种情况下会把消息标成发送失败，这里用同一判据对齐。

        :return: 本次被判定失败的消息（调用方负责刷新界面）
        """
        now = time.time()
        expired: list[Message] = []
        with self._peers_lock:
            for key, (msg, sent_at) in list(self._pending_acks.items()):
                if now - sent_at < timeout:
                    continue
                self._pending_acks.pop(key, None)
                msg.state = MessageState.FAILED
                msg.error = "对方没有回应"
                expired.append(msg)
        for msg in expired:
            self.log(f"消息 #{msg.packet_no} 回执超时，标记为发送失败")
        return expired

    # ------------------------------------------------------------------
    # 出站：文件协商
    # ------------------------------------------------------------------

    def request_file(
        self,
        peer_ip: str,
        packet_no: int,
        file_id: int,
        *,
        offset: int = 0,
        is_dir: bool = False,
    ) -> bool:
        """请求对方通过 TCP 发送文件数据。

        附加段格式 ``<报文号>:<文件号>[:<偏移>]``；请求目录时改用
        ``GETDIRFILES`` 以取得目录清单（[SPEC]）。

        注意：这条 UDP 报文只是"通知对方准备好发"，
        真正的数据搬运需要随后主动 connect 到对方的 TCP 端口。
        """
        cmd = Command.GETDIRFILES if is_dir else Command.GETFILEDATA
        extra = f"{packet_no}:{file_id:x}"
        if offset:
            extra += f":{offset}"
        p = self._build(
            cmd,
            sender_name=self.user_name,
            sender_host=self.host_name,
            extra=extra,
            peer_ip=peer_ip,
        )
        return self._send_to(peer_ip, self._wire(p, peer_ip))

    def build_tcp_file_request(
        self,
        peer_ip: str,
        packet_no: int,
        file_id: int,
        *,
        offset: int = 0,
        is_dir: bool = False,
    ) -> bytes:
        """构造"TCP 连接建立后要立刻发出去"的文件请求报文。

        ★ **这条报文是文件传输能成立的关键，不是可选步骤。**

        证据（独立实现 ``compilelife/feiq``，其 README 声明与飞秋实测互通）：

        * 发送方 ``onTcpClientConnected()``：``accept`` 之后**第一件事就是
          ``recv()``**，从这条请求里取出 ``报文号/文件号/偏移``，才决定推哪个文件；
        * 接收方 ``requestFileData()``：``connect`` 成功后**立刻 ``send()``**
          一个完整 IPMSG 报文，然后才开始收数据。

        也就是说，"只在 UDP 上发 ``GETFILEDATA``、TCP 上什么都不发"是行不通的：
        发送方会一直阻塞在 ``recv`` 上，双方互等至超时。现象正是
        **"文件邀约收得到（UDP 阶段正常），文件却永远传不完（TCP 阶段死等）"**。

        三个数值都写**十六进制**（参考实现用粘性的 ``std::hex`` 输出，
        解析侧 ``stoi(..., 16)`` 对应），末尾补一个 NUL 作为 TCP 流上的边界。
        """
        cmd = Command.GETDIRFILES if is_dir else Command.GETFILEDATA
        extra = f"{packet_no:x}:{file_id:x}:{offset:x}"
        p = self._build(
            cmd,
            sender_name=self.user_name,
            sender_host=self.host_name,
            extra=extra,
            peer_ip=peer_ip,
        )
        return self._wire(p, peer_ip) + b"\x00"

    def release_files(self, peer_ip: str, packet_no: int, file_id: int) -> bool:
        """宣告放弃接收，让对方回收资源（飞秋的"取消传输"）。"""
        p = self._build(
            Command.RELEASEFILES,
            sender_name=self.user_name,
            sender_host=self.host_name,
            extra=f"{packet_no}:{file_id:x}",
            peer_ip=peer_ip,
        )
        return self._send_to(peer_ip, self._wire(p, peer_ip))

    def send_read_receipt(self, peer_ip: str, packet_no: int) -> bool:
        """通知对方消息已读（``IPMSG_READMSG``）。

        对应飞秋"对方打开信息时通知"选项。
        """
        p = self._build(
            Command.READMSG,
            sender_name=self.user_name,
            sender_host=self.host_name,
            extra=str(packet_no),
            peer_ip=peer_ip,
        )
        return self._send_to(peer_ip, self._wire(p, peer_ip))

    def send_getinfo(self, peer_ip: str) -> bool:
        """索取对方版本信息（``IPMSG_GETINFO``）。"""
        p = self._build(
            Command.GETINFO,
            sender_name=self.user_name,
            sender_host=self.host_name,
            peer_ip=peer_ip,
        )
        return self._send_to(peer_ip, self._wire(p, peer_ip))

    # ------------------------------------------------------------------
    # 入站：报文处理
    # ------------------------------------------------------------------

    def _on_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        remote_ip = addr[0]
        # 群消息是**私有封套**（`1_lbt6_0#…#9:…:4194339:<密文>`），载荷是二进制
        # 密文，走不了 Packet 解析 —— 必须先分流，否则会掉进"收到无法解析的
        # 报文"那一支，现象是"群里静悄悄"（§2.89）。
        #
        # ⚠ 不能只看 `1_lbt6_0#` 前缀：**普通报文也是这个前缀**（飞秋兼容 Ver
        #   段就是这形状），那样会把所有报文都吞进群分支 —— 2026-11-05 实测
        #   一次，症状是"两个引擎互相看不见"（握手全失败）。
        #   真判据：封套第 6 段是**密文长度**，普通报文那里恒为 0。
        if data.startswith(b"1_lbt6_0#"):
            head = data.split(b"#", 7)
            if len(head) == 8:
                encrypted = head[5].isdigit() and int(head[5]) > 0
                # ★ 1.8.29：**明文群报文（0x9B/0x9C）密文长度也是 0**，只按长度
                #   分流会把它们当普通报文 → 掉进"暂未处理的命令"，现象是
                #   "原版点下载，本版没反应"。再按**载荷形状**补一道判据。
                if encrypted or gmsg.looks_like_group_payload(head[7]):
                    self._on_group_datagram(data, addr)
                    return
        # 记住对方从哪个端口发的，回包发给源端口（标准端口时等价于 2425）
        self._peer_ports[remote_ip] = addr[1]
        self._remember_peer_mac(remote_ip, data)
        # ★ 1.8.10 全量抓包（诊断开关）：单播通道的每一条都先留原件。
        self._capture_datagram("uni", data, addr)
        # encoding=None -> 先嗅探命令字段里的 UTF-8 能力位再解码。
        # 不能写死 UTF-8：飞秋的昵称/正文是 GBK，硬按 UTF-8 解会乱码。
        packet = pkt.Packet.from_bytes(data)
        if packet is None:
            self.log(f"收到无法解析的报文（{remote_ip}，{len(data)} 字节）")
            return

        # 对端声明了 UTF-8 能力就记下来，之后对它改用 UTF-8 收发
        self._note_encoding_capability(remote_ip, packet)

        # 过滤自己发出的广播回环。
        # 判据是"报文指纹是不是我们自己刚发的"，**不是**"主机名相同" ——
        # 后者在同一台机器上跑着另一个客户端时会把真实对端一起误杀，
        # 而那正是"本客户端与原版飞秋同机联调"的常规场景。
        if self._is_own_echo(packet, remote_ip):
            return

        # 任何来自对端的报文都是"它还活着"的证据（§2.28）。
        # 过去只有 BR_ENTRY/ANSENTRY/SENDMSG 会 touch，回执、正在输入、
        # 图片分块、0xC1 这类高频报文统统不算数 —— 一个安安静静挂着的
        # 原版会在 stale_timeout 后被误判离线（它明明只是没说话）。
        # 真正的下线有 BR_EXIT 兜底，这里多 touch 一次没有副作用。
        with self._peers_lock:
            known = self.peers.get(remote_ip)
            if known is not None:
                known.touch()

        base = packet.command_id
        # ★ 诊断（README §2.51）：走完清单流逐字节对照之后，"我们→原版 发文件夹"
        #   唯一还没做过字节级对照的东西就是**邀约报文本身**了。这里把整条报文的
        #   原始 hex 留一行，就能和原版自己发的邀约做 byte diff —— 以前只记附加段
        #   的解析结果，Ver 段（MAC 槽）、报文号、分隔符、编码差异全看不出来。
        #   只在"带 FILEATTACHOPT 的 SENDMSG"上记，量很小，不会刷屏。
        if (base == Command.SENDMSG
                and packet.option_flags & int(Option.FILEATTACHOPT)):
            self.log(
                f"附件邀约原始字节 {len(data)} 字节 @{remote_ip}：{data.hex()}"
            )
        # ★ 共享相关报文同样留一行原始 hex（1.7.1）。
        #   起因：用户报「访问原版的加密共享，输对密码仍说密码不对」，而我们这边
        #   发的 `0x92` 形态看着是对的 —— 只有把**双方原文**摆在一起才能定案
        #   （对方回的到底是哪一句错误串、附加段是什么形状，一眼可辨）。
        #   量很小：一次「要清单」最多几条，不刷屏。
        if base in (
            Command.SHARE_PUB_REQ,
            Command.SHARE_LIST_REQ,
            # SHARE_PWD 不在此列：密码加扰可逆，原文 hex 等于明文密码
            Command.SHARE_PUB_ANS,
            Command.SHARE_LIST_ANS,
            Command.SHARE_OPEN_DIR_REQ,
            Command.SHARE_OPEN_DIR_PUB_REQ,
            Command.SHARE_OPEN_DIR_PUB_ANS,
            # ★ 1.9.3（§2.140）：原版点了「下载 / 下载并退出」发的是它，
            #   载荷就 ``序号_HH:MM``。以前这条不在白名单里，用户报"点下载
            #   没反应"时日志里**一个字都没有**，只能靠 `_on_share_download`
            #   那行中文猜。留一行原文，序号口径一眼可辨。
            Command.SHARE_DOWNLOAD_REQ,
            Command.SHARE_GET_FILE_REQ,
        ):
            self.log(
                f"共享报文【收】cmd=0x{base:02X} @{remote_ip} "
                f"extra={packet.extra!r} 原文={data.hex()}"
            )
        try:
            # ★ 协议铁律 #2：**只要对端置了 SENDCHECKOPT，就得回 RECVMSG**，
            #   与命令号无关。这条以前只写在 `_handle_sendmsg` 里，于是飞秋发来的
            #   `0x1D8`（= 0xD8 | SENDCHECKOPT）落到"暂未处理"分支、**永远等不到
            #   回执**（实测见 README §2.22：向虚机飞秋发一次窗口抖动，它回三条
            #   —— `0x1D8` + `0xD2` + `0x77`，其中前两条我们当时都不认识）。
            #   提到这里之后，任何命令（含未知的）都能被正确确认。
            #   回执只带原报文号、不含业务含义，所以对任何命令都安全；
            #   唯一要排除的是 RECVMSG 自己 —— 给回执再回执是毫无意义的乒乓。
            if (base != Command.RECVMSG
                    and packet.option_flags & int(Option.SENDCHECKOPT)):
                ack = self._build(
                    Command.RECVMSG,
                    sender_name=self.user_name,
                    sender_host=self.host_name,
                    extra=str(packet.packet_no),
                    peer_ip=remote_ip,
                )
                self._send_to(remote_ip, self._wire(ack, remote_ip))

            if base == Command.BR_ENTRY:
                self._handle_entry(packet, remote_ip)
            elif base == Command.BR_EXIT:
                self._handle_exit(packet, remote_ip)
            elif base == Command.ANSENTRY:
                self._handle_entry(packet, remote_ip)
            elif base == Command.BR_ABSENCE:
                self._handle_absence(packet, remote_ip)
            elif base == Command.SENDMSG:
                self._handle_sendmsg(packet, remote_ip)
            elif base == Command.SENDIMAGE:
                # 飞秋私有 0xC0「发送图片」= **分块 JPEG**（README §2.25）。
                # ⚠️ 绝对不能当 SENDMSG 处理：0xC0 的第一个附加段是
                # `<传输号>|<总字节>|<偏移>|...|#` 这样的头部，不是正文；
                # 按附件清单去解只会得到乱码，而且真正的图片字节会被丢掉。
                self._handle_image_chunk(packet, remote_ip)
            elif base == Command.SENDIMAGEACK:
                # 图片分块回执：只用来判断"还要不要重发"。我们现在固定发 3 遍
                # （与原版在**收不到回执**时的行为一致），所以这里不做处理，
                # 只记一条**调试**日志 —— 免得它落进"暂未处理的命令"里刷屏（§2.25）。
                # 注意用 log.debug 而不是 self.log：一张 242 块 × 3 遍的图会回来
                # 700 多条回执，走 self.log 会把 INFO 日志彻底淹掉（实测）。
                log.debug("%s 回执图片分块 %s", remote_ip, packet.extra_scalar)
                # ★ 1.9.26（§2.166）：原版**作为接收方**发的回执必须留一个原件，
                #   才能和我们自己发的 ``0xC1`` 逐字节 diff。以前只有 log.debug，
                #   而打包版没有控制台 —— 等于什么都没留下。
                if remote_ip not in self._ack_raw_logged:
                    if len(self._ack_raw_logged) > 32:
                        self._ack_raw_logged.clear()
                    self._ack_raw_logged.add(remote_ip)
                    raw = getattr(packet, "raw", b"") or b""
                    self.log(
                        f"{remote_ip} 回了一张图片分块回执（0xC1），"
                        f"载荷={packet.extra_scalar!r}，原始字节 {len(raw)} 个："
                        f"{raw.hex()}"
                    )
            elif base == Command.RECVMSG:
                self._handle_recvmsg(packet, remote_ip)
            elif base == Command.READMSG:
                self._handle_readmsg(packet, remote_ip)
            elif base == Command.GETINFO:
                self._handle_getinfo(packet, remote_ip)
            elif base == Command.SENDINFO:
                self._handle_sendinfo(packet, remote_ip)
            elif base == Command.GETFILEDATA:
                self._handle_getfiledata(packet, remote_ip)
            elif base == Command.GETDIRFILES:
                self._handle_getdirfiles(packet, remote_ip)
            elif base == Command.RELEASEFILES:
                self._handle_releasefiles(packet, remote_ip)
            elif base == Command.KNOCK:
                self._handle_knock(packet, remote_ip)
            elif base in (Command.SENDINPUTING, Command.SENDINPUTEND):
                self._handle_typing(packet, remote_ip, base == Command.SENDINPUTING)
            elif base == Command.SHARELISTREQ:
                self._upsert_peer(packet, remote_ip)
                self._fire(
                    self.on_share_list_request, remote_ip, packet.extra_scalar
                )
            elif base == Command.SHARELISTANS:
                self._upsert_peer(packet, remote_ip)
                code = share_io.decode_list_error(packet.extra_scalar)
                if code:
                    # 本版通道的"要密码"：JSON 错误包，走和原版错误串同一条路
                    self._fire(self.on_share_list_error, remote_ip, code)
                else:
                    self._fire(
                        self.on_share_list,
                        remote_ip,
                        share_io.decode_list(packet.extra_scalar),
                    )
            elif base == Command.SHAREGET:
                self._upsert_peer(packet, remote_ip)
                name, rel_path = share_io.decode_get(packet.extra_scalar)
                self._fire(self.on_share_get, remote_ip, name, rel_path)
            elif base in (Command.SHARE_PUB_REQ, Command.SHARE_LIST_REQ):
                # 原版飞秋要共享列表（§2.84）。0x94 = 公开那一路，
                # 0x90 = 走密码那一路 —— 两者的**应答命令号不同**，所以要把
                # 是哪个请求记下来（回答时用同一个通道，否则原版不认）。
                self._upsert_peer(packet, remote_ip)
                if base == Command.SHARE_PUB_REQ:
                    self._fire(self.on_share_public, remote_ip)
                else:
                    # ★ 传**原始**附加段，不传 extra_scalar：密码可能不在第一段
                    # （`\x00密码` 这种），extra_scalar 只取第一段会把它丢掉，
                    # 结果就是对端明明输对了却一直报"密码不符"。
                    self._fire(self.on_orig_share_list, remote_ip, packet.extra)
            elif base == Command.SHARE_PWD:
                self._upsert_peer(packet, remote_ip)
                # ★ 1.7.5：还要把**原始字节**一起带上 —— 原版的密码是逐字节
                # ``^0x7F`` 加扰的，加扰后可能不是合法 GBK，`extra` 那条路
                # 已经把它解码坏了，只有原始字节还能还原（§2.86 ⑲）。
                self._fire(
                    self.on_share_password,
                    remote_ip,
                    packet.extra,
                    packet.raw_extra,
                )
            elif base in (Command.SHARE_PUB_ANS, Command.SHARE_LIST_ANS,
                          Command.SHARE_OPEN_DIR_PUB_ANS):
                # 原版回列表（一条一个报文）。载荷原样往上传：可能是条目串，
                # 也可能是 `Error:Input Password!` 这类错误串。
                # ★ 1.9.1（§2.136）：``0x99`` 是"进目录"的应答，载荷格式与
                #   ``0x95`` 完全相同 ⇒ 走同一条汇聚流程，只是日志里号不一样。
                self._upsert_peer(packet, remote_ip)
                self._fire(
                    self.on_share_answer,
                    remote_ip,
                    packet.extra_scalar,
                    base,
                )
            elif base == Command.SHARE_DOWNLOAD_REQ:
                # 原版点「下载」：附加段 `序号_HH:MM`（§2.84 实测）。
                # 我们要做的是**主动发文件**，没有"同意/拒绝"这种应答。
                self._upsert_peer(packet, remote_ip)
                self._fire(self.on_share_download, remote_ip, packet.extra_scalar)
            elif base == Command.SHARE_GET_FILE_REQ:
                # ★ 1.9.3（§2.142）：从聊天窗打开的那扇共享窗里点「下载」发的是
                #   这条，载荷 `\相对目录>序号<HH:MM<文件名`。和 0x93 一样，
                #   正确动作是主动发文件邀约。
                self._upsert_peer(packet, remote_ip)
                self._fire(self.on_share_get_file, remote_ip, packet.extra_scalar)
            elif base in (Command.SHARE_OPEN_DIR_REQ,
                          Command.SHARE_OPEN_DIR_PUB_REQ):
                # 原版双击目录行：附加段 `序号::HH:MM::\相对路径`。
                # ★ 1.9.1（§2.136）：**原版实际发 ``0x98``**，``0x96`` 是另一条
                #   同构命令。两条都进同一个处理器，但**回的命令号不一样**
                #   （0x96→0x95、0x98→0x99），所以把 base 一起传下去。
                self._upsert_peer(packet, remote_ip)
                self._fire(
                    self.on_share_open_dir, remote_ip, packet.extra_scalar, base
                )
            elif base == GROUP_SEQ_NOTICE_CMD:
                # ★ 1.8.6：这就是 §2.89 ⑯ 说的「群内最后序号」周期广播。
                #   以前落进 else 当未知命令只记日志/存样本，本版 seq 永远只有
                #   本机开机毫秒；虚机开机更久时（实测水位 1257 万）我们发的
                #   群消息 seq 落后 ⇒ 原版**静默丢弃**，界面却显示"已发送到群"。
                seq = parse_group_seq_notice(packet.extra_scalar)
                if seq > 0:
                    self._fire(self.on_group_floor, seq)
                # 只为 touch（任何报文都算"这个人在线"），**不能**当身份扩展段：
                # 这条的附加段是 ``000000c6|15235767#`` 这样的水位串，1.8.19 及以前
                # 会把它写进好友昵称（用户报的"标题栏乱码"就是它，§2.108）。
                self._upsert_peer(packet, remote_ip)
            elif base == int(Command.OPEN_YOU):
                # ★ 1.9.97（§2.262）：对端双击了我们 → 把聊天窗弹出来。
                #   飞秋自己会开窗，但"对面也弹"是它的对等语义；我们不弹，
                #   用户看到的是"双击了没反应"。勿扰/最小化等策略交给 UI。
                #
                # ★★ 1.10.1（用户 2026-12-10 报障）：程序**刚启动**时飞秋会把
                #   ``OPEN_YOU`` 重发一遍（它那端开着与我们的聊天窗，我们一上线
                #   它就"把对面窗口也拉起来"）。照单全收的结果是"每次启动都自动
                #   弹出一个好友的聊天窗"。启动后 15 秒内的请求只记日志不弹窗 ——
                #   真人双击不会卡在这 15 秒里，飞秋的重发恰好卡在这里。
                self._upsert_peer(packet, remote_ip)
                # ★ 1.10.1：静默策略放在界面层（按"自动/用户主动"区分），
                #   服务层只负责如实上报，别再自己拦一道。
                self.log(f"对端要求打开聊天窗 OPEN_YOU(0x77) 来自 {remote_ip}")
                if self.on_open_chat is not None:
                    self.on_open_chat(remote_ip, packet.sender_name)
            elif base == int(Command.GETPUBKEY):
                # ★ 1.9.96（§2.261）：见 reply_pubkey_request 的说明。
                #   先 upsert（它确实是活着的），再回一条 0x73。
                self._upsert_peer(packet, remote_ip)
                if base not in self._ignored_logged:
                    self._ignored_logged.add(base)
                    self.log(
                        f"对端请求公钥/探活 {packet.command_label} 来自 {remote_ip}"
                        f"（已回 0x73，等待对方下一步）"
                    )
                self.reply_pubkey_request(remote_ip, packet.packet_no)
            elif base in KNOWN_IGNORED_COMMANDS:
                # ★ 1.9.66（§2.220）：已经弄清、但不需要处理 —— 只报一次，
                #   不落盘、不每包刷日志（否则 unknown_cmd 会被它俩占满）。
                if base not in self._ignored_logged:
                    self._ignored_logged.add(base)
                    self.log(
                        f"已知命令 {packet.command_label} 来自 {remote_ip}"
                        f"（语义已查清、不需要处理，不再记录与落盘）"
                    )
            else:
                # 未实现的命令不应中断流程，只记录。
                # 首次见到某个未知命令时连**原始字节**一起 dump：`0xD0~0xDF` 是
                # 飞秋的私有扩展段，光有命令号判不出语义 —— `0xD2` 就是靠 dump 才
                # 确认为"窗口抖动的回应"的（README §2.22）。同一个 (命令, 来源)
                # 只详录一次：未知命令常是第三方软件在同一端口上的心跳，不节流会刷屏。
                key = (base, remote_ip)
                if key in self._unknown_logged:
                    self.log(f"暂未处理的命令 {packet.command_label} 来自 {remote_ip}")
                else:
                    self._unknown_logged.add(key)
                    # ★ 上限从 400 提到 4000：飞秋的私有报文经常 700+ 字节
                    #   （2026-10-31 抓加群邀请 `0xC5` 就是 724 字节，旧的 400
                    #   上限正好把后面 324 字节切掉，而群号很可能就在那里面）。
                    raw = data[:4000]
                    text = "".join(chr(b) if 32 <= b < 127 else "." for b in raw)
                    self.log(
                        f"暂未处理的命令 {packet.command_label} 来自 {remote_ip}"
                        f"；报文 {len(data)} 字节（首次出现，记录原始内容）\n"
                        f"        hex: {raw.hex(' ')}\n"
                        f"        txt: {text}"
                    )
                # 日志行再长也有限，而且重发之间**字节会变**（原版那几包尾巴里
                # 全是进程地址）—— 落盘存原件才能做 diff。见 `_dump_unknown`。
                self._dump_unknown(base, data, remote_ip)
        except Exception as exc:  # 任何处理器异常都不能影响接收线程
            log.exception("处理报文失败: %s", exc)

    def _remember_peer_mac(self, ip: str, data: bytes) -> None:
        """从报文封套第 3 段记下对方真 MAC（12 位十六进制才算数）。"""
        try:
            head = data.split(b"#", 3)
            if len(head) < 3:
                return
            mac = head[2].decode("ascii", "ignore").strip().upper()
            if len(mac) == 12 and all(c in "0123456789ABCDEF" for c in mac):
                if self.peer_macs.get(ip) != mac:
                    self.peer_macs[ip] = mac
        except Exception:                                    # noqa: BLE001
            log.debug("记录对端 MAC 失败 ip=%s", ip, exc_info=True)

    def _dump_unknown(self, base: int, data: bytes, ip: str) -> None:
        """把未知命令的**完整**原始报文落盘到 ``<工作目录>/unknown_cmd/``。

        为什么不能只靠日志：日志里那段 hex 是我自己拼的字符串，一旦设了长度
        上限就会静默截断 —— 2026-10-31 抓加群邀请（``0xC5``，724 字节）时
        旧的 400 字节上限正好切掉了后面 324 字节，而群号/群名很可能就在那里。

        另外：原版对同一条邀请是**每 4 秒重发一次**的，把每一份都存下来才能
        diff 出"哪些字节在变"。实测 0xC5 的尾巴里全是 ``68 a7 19 00``、
        ``ca 82 a5 76`` 这种进程地址 —— 每次重发都不同，说明那是**未初始化的
        堆内存**，不是要复刻的结构；这种结论只有存原件才看得出来。

        上限 10 份：端口上还可能有第三方软件的心跳，每个命令留 10 份够看。
        """
        if base in KNOWN_IGNORED_COMMANDS:
            return
        count = self._unknown_dumps.get(base, 0) + 1
        self._unknown_dumps[base] = count
        if count > 10:
            return
        try:
            # 就地导入：`store.config` 会探测工作目录，网络层不该在 import 期
            # 就把它拉进来（测试里重定向数据目录是"先改环境再建对象"）。
            from ..store.config import data_dir

            folder = os.path.join(data_dir(), "unknown_cmd")
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, f"0x{base:04X}_{count:02d}.bin")
            with open(path, "wb") as fh:
                fh.write(data)
            self.log(f"未知命令原件已存 {path}（{len(data)} 字节）")
        except OSError as exc:      # 只读目录/权限不足：取证失败不该影响收报文
            log.debug("存未知命令原件失败: %s", exc)

    def _capture_datagram(self, channel: str, data: bytes, addr) -> None:
        """全量抓包（``LINX_CAPTURE=1`` 时才生效）：一条入站报文原样落盘。

        与 :meth:`_dump_unknown` 的分工：那个按"我们还不认识的命令"挑着存
        （每个命令 10 份）；这个**不挑命令**、按到达顺序存，文件名带序号 /
        时刻 / 通道 / 来源 / 命令号 / 长度，用来复盘"用户点了这一下，对端到底
        回了什么"。上限 600 份，超了就静默停止（诊断开关，不该拖垮长时间运行）。
        """
        if not self._capture_all:
            return
        self._capture_seq += 1
        seq = self._capture_seq
        if seq > 600:
            return
        ip = ""
        try:
            ip = str(addr[0]) if addr else ""
        except (IndexError, TypeError):
            ip = ""
        try:
            from ..store.config import data_dir

            cmd = gmsg.group_command_of(data)
            tag = f"cmd{cmd:04X}" if cmd is not None else "plain"
            stamp = time.strftime("%H%M%S")
            folder = os.path.join(data_dir(), "unknown_cmd", "raw")
            os.makedirs(folder, exist_ok=True)
            name = f"{seq:04d}_{stamp}_{channel}_{ip}_{tag}_{len(data)}B.bin"
            with open(os.path.join(folder, name), "wb") as fh:
                fh.write(data)
            if seq <= 40:
                self.log(
                    f"抓包 #{seq} [{channel}] {ip} {len(data)} 字节 {tag} → {name}"
                )
        except OSError as exc:
            log.debug("全量抓包落盘失败: %s", exc)

    def _capture_outbound(
        self, data: bytes, target: str, port: int, kind: str
    ) -> None:
        """出站全量抓包（``LINX_CAPTURE_OUT=1`` 时才生效）：一条报文原样落盘。

        §2.194 的取证缺口就是这一段：现场只剩我们自己拼的日志行
        （占位标记 + 首块头 + 前 16 字节载荷），而"到底哪一条把原版打崩"
        要看的是**逐字节原件** —— 尾部多不多一个 ``\\x00``、发给了哪几个 IP、
        组播占位和首块之间隔了多少毫秒。这些都是日志给不出的。

        文件名一次性带全部索引字段，方便给用户一句"把这个目录打包发我"：

            ``00042_232614123_uni_172.26.50.37_2425_cmd00C0_637B.bin``
             序号   时刻(毫秒) 通道 目标IP        端口  命令号   长度

        ``kind`` 是 ``uni``（单播 ``sendto``）或 ``mcast``（组播逐网卡发）。
        只记录**真的发出去**的：:meth:`UdpTransport._notify_sent` 在 ``sendto``
        成功之后才回调 —— 发失败的对端根本没看见，混进来会让取证结论跑偏。
        """
        if not self._capture_out:
            return
        with self._capture_out_lock:
            self._capture_out_seq += 1
            seq = self._capture_out_seq
        if seq > self._capture_out_limit:
            return
        now = time.time()
        stamp = (
            time.strftime("%H%M%S", time.localtime(now))
            + f"{int(now * 1000) % 1000:03d}"
        )
        cmd = outbound_command_of(data)
        tag = f"cmd{cmd:04X}" if cmd is not None else "plain"
        try:
            from ..store.config import data_dir

            folder = os.path.join(data_dir(), "unknown_cmd", "out")
            os.makedirs(folder, exist_ok=True)
            name = (
                f"{seq:05d}_{stamp}_{kind}_{target}_{int(port)}_"
                f"{tag}_{len(data)}B.bin"
            )
            with open(os.path.join(folder, name), "wb") as fh:
                fh.write(data)
            if seq <= 40:
                self.log(
                    f"出站抓包 #{seq} [{kind}] → {target}:{int(port)} "
                    f"{len(data)} 字节 {tag} → {name}"
                )
        except OSError as exc:
            log.debug("出站抓包落盘失败: %s", exc)

    def _is_own_group_datagram(self, raw: bytes) -> bool:
        """这条群报文是不是**本机自己发的**（组播回声）。

        判据取报文 Ver 段第 3 段那个明文 MAC（它同时是 Blowfish 密钥）：
        等于本机的群身份 MAC 或真网卡 MAC，就是自己发的。群消息本身也用同一
        判据过滤回声（``_on_group_datagram`` 里的 ``msg.key`` 比较），这里只是
        在**解密之前**补一份，供取证落盘用。
        """
        parts = raw.split(b"#", 3)
        if len(parts) < 4:
            return False
        mac = parts[2].decode("ascii", "replace").upper()
        if not mac:
            return False
        own = {
            (self._group_mac or "").upper(),
            (primary_mac() or "").upper(),
        }
        own.discard("")
        return mac in own

    def _dump_group_share_plain(self, plain: bytes, ip: str) -> None:
        """存**解密后**的原版群共享清单明文（不用再拿 MAC 串解一遍）。

        与 :meth:`_dump_unknown` 分开：那边存 UDP 原件（含封套 + Blowfish 密文），
        这里存解密出来的字节，才是要定案的那段结构。1.8.8 之前 0xAC 因为
        明文头没有 ``_seq`` 被整包判成 ``None``，两样都没留下（§2.94）。
        """
        count = self._group_share_plain_dumps + 1
        self._group_share_plain_dumps = count
        if count > 10:
            return
        try:
            from ..store.config import data_dir

            folder = os.path.join(data_dir(), "unknown_cmd")
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, f"GROUPSHARE_PLAIN_{count:02d}.bin")
            with open(path, "wb") as fh:
                fh.write(plain)
            self.log(
                f"原版群共享清单明文已存 {path}（{len(plain)} 字节，来自 {ip}）"
            )
        except OSError as exc:
            log.debug("存群共享清单明文失败: %s", exc)

    # ---- 成员 ----
    def _handle_entry(self, packet: pkt.Packet, ip: str) -> None:
        """对方上线 / 通报在线（``BR_ENTRY`` / ``ANSENTRY``）。"""
        # ★ 只有这一类报文的附加段才是身份扩展段（用户名\0登录名\0分组名\0状态）
        peer, is_new = self._upsert_peer(packet, ip, entry_extra=True)
        if is_new and self.on_peer_online:
            self.on_peer_online(peer)
        elif not is_new and self.on_peer_updated:
            self.on_peer_updated(peer)

        # 收到 BR_ENTRY 必须回 ANSENTRY，否则对方看不到我们
        if packet.command_id == Command.BR_ENTRY:
            ans = self._build(
                Command.ANSENTRY,
                sender_name=self.user_name,
                sender_host=self.host_name,
                extra=self._build_entry_extra(self.absence),
                options=CAPABILITY_OPTIONS,
                peer_ip=ip,
            )
            self._send_to(ip, self._wire(ans, ip))

    def _handle_exit(self, packet: pkt.Packet, ip: str) -> None:
        with self._peers_lock:
            peer = self.peers.pop(ip, None)
        if peer is not None and self.on_peer_offline:
            self.on_peer_offline(peer)
            self.log(f"{peer.display_name} 下线")

    def _handle_absence(self, packet: pkt.Packet, ip: str) -> None:
        """状态变更或改名。"""
        # ★ 状态变更也带身份扩展段（改名就是靠这条），同样 entry_extra=True
        peer, is_new = self._upsert_peer(packet, ip, entry_extra=True)
        if is_new and self.on_peer_online:
            self.on_peer_online(peer)
        elif self.on_peer_updated:
            self.on_peer_updated(peer)

    def _upsert_peer(
        self, packet: pkt.Packet, ip: str, *, entry_extra: bool = False
    ) -> tuple[Peer, bool]:
        """插入或更新对端记录，返回 (对端, 是否新上线)。

        :param entry_extra: 这条报文的附加段是**飞秋的身份扩展段**
            （``用户名\\0登录名\\0分组名\\0状态码``）。只有 ``BR_ENTRY`` /
            ``ANSENTRY`` / ``BR_ABSENCE`` 是，其余命令的附加段都是**业务载荷**，
            绝不能拿去当昵称（见 :meth:`_parse_entry_extra` 的注释）。
        """
        name, host, login, group, signature, version, absence = self._parse_entry_extra(
            packet, entry_extra=entry_extra
        )

        with self._peers_lock:
            peer = self.peers.get(ip)
            is_new = peer is None
            if peer is None:
                peer = Peer(ip=ip)
                self.peers[ip] = peer

            # ★ 1.8.17：用**解析后的名字**，不是 ``packet.sender_name``。
            #   飞秋的附加段第 1 段才是**用户名（昵称）**（`用户名\0登录名\0
            #   分组名\0状态码`），报文头那个字段可能只是登录名。以前这里直接取
            #   报文头 ⇒ 别人的昵称永远进不来，好友列表只能显示登录名。
            # ★★ 1.8.20：**只有身份类报文能改名**（§2.108）。别的命令（聊天、
            #   群水位、共享清单……）连同报文头那个名字都不许覆盖 —— 它们的
            #   ``sender_name`` 只是"发这条包的人"，而飞秋改名走的是
            #   ``BR_ABSENCE``。新出现的对端例外：总得先有个名字，拿报头那个。
            if entry_extra or is_new:
                peer.name = name or peer.name
            peer.host = packet.sender_host or peer.host
            if login:
                peer.login_name = login
            if group:
                peer.group = group
            if signature:
                peer.signature = signature
            # 版本信息有两个来源，优先级从高到低：
            #   1. **Ver 段** —— 飞秋把版本/能力/MAC 都塞在那里
            #      （`1_lbt6_0#128#<MAC>#0#0#0#4000#9`），实测 ANSENTRY 就带着；
            #   2. 附加段 —— 标准 IPMSG 客户端才走这条路（SENDINFO）。
            # 只采信"能解析成飞秋格式"的 Ver 段，否则会把规范值 "1" 当成版本号。
            if parse_feiq_version(packet.version):
                peer.version = packet.version
            elif version:
                peer.version = version
            if absence is not None:
                peer.absence = absence
            peer.touch()

        return peer, is_new

    # ---- 消息 ----

    def register_group_image_slot(
        self, transfer_id: str, msg: Message, ip: str = ""
    ) -> None:
        """登记一条**群消息**作为 ``0xC0`` 分块图的落点（§2.157 / §2.158）。

        由 ``LinxEngine._on_group_wire`` 在收到带 ``/~#><tid><B~`` 的群文本时
        调用。**两份索引都留**：

        * ``_group_image_slots[tid]``：精确匹配，最快；
        * ``_recent_group_images[ip]``：v163 真机证明只靠 tid 会漏 —— 23:13:35
          群消息落地成 ``kind=image / att=''``，23:13:39 分块收齐却没挂上，
          用户看到「只显示了个时间」。组播标记里的编号与 ``0xC0`` 分块头
          的传输号未必是同一个，所以补一条**不依赖 tid** 的兜底落点。
        """
        tid = (transfer_id or "").strip()
        if tid:
            self._group_image_slots[tid] = msg
            if len(self._group_image_slots) > 128:
                # 丢最老的，防止永远收不到分块的占位把表撑大
                self._group_image_slots.pop(next(iter(self._group_image_slots)))
        if ip:
            self._recent_group_images[ip] = (msg, time.time())

    def _take_recent_group_image(self, ip: str) -> Optional[Message]:
        """取一条**还没挂图**的近期群图片消息（60 秒内有效）。

        先按同 IP 精确找；找不到时，若全表**只剩唯一一条**未过期的群图
        消息，也认它 —— 组播 ``226.81.9.8`` 的源地址可能来自另一张网卡，
        随后单播 ``0xC0`` 分块的源 IP 未必与之相同（真机多网卡常见）。
        绝不猜"两条里哪条更近"：有歧义就宁可不兜，让它走 tid 精确匹配。

        只在确实存在时移除 —— 挂过一次就不再重复接图。过期的顺手清掉。
        """
        now = time.time()
        for key, (_msg, when) in list(self._recent_group_images.items()):
            if now - when > 60.0:
                self._recent_group_images.pop(key, None)
        item = self._recent_group_images.pop(ip, None)
        if item is None:
            if len(self._recent_group_images) == 1:
                key = next(iter(self._recent_group_images))
                item = self._recent_group_images.pop(key, None)
        return item[0] if item else None

    def lookup_image_slot(self, ip: str, transfer_id: str) -> Optional[Message]:
        """取并移除该传输号的图片槽位：**群优先，单聊次之，时间兜底保底**。

        ★ 1.9.18 改了优先级（§2.158）：原版**单聊**发图会先来一条
        ``SENDMSG`` 占位，登记到 ``_image_slots[(ip, tid)]``；群图如果
        也带单播占位，按"单聊优先"就会被它抢走 ⇒ 群里只剩时间戳、
        单聊窗反倒多一条图。所以：

        1. 近期有群图消息（同 IP 优先，全表唯一时也认）⇒ **直接归群**，
           并把同 tid 的单聊槽位清掉；
        2. 否则按 tid 找群占位；
        3. 最后才是单聊占位（真正的单聊图走这条）。

        注意：v163 真机日志里原版发群图**没有**单播占位，所以第 1、2 条
        才必须都不依赖那个占位存在。⚠️ §2.158 曾写过"我们发出去时要补
        单播占位"，v164 真机证明那条报文会让原版闪退，1.9.19 已整段删除；
        接收侧这套兜底与发送侧形状**没有**对应关系，别再互相推。

        ``_handle_image_chunk`` 与 ``LinxEngine._on_inline_image_data`` 都走
        这里，保证"分块比占位先到 / 没有单播占位 / tid 对不上"都能挂上图。
        """
        group_msg = self._take_recent_group_image(ip)
        if group_msg is not None:
            # 这条图属于群，别再让同 tid 的单聊占位冒出一条多余消息
            self._image_slots.pop((ip, transfer_id), None)
            self._group_image_slots.pop(transfer_id, None)
            return group_msg
        slot = self._group_image_slots.pop(transfer_id, None)
        if slot is None:
            slot = self._image_slots.pop((ip, transfer_id), None)
        return slot

    def take_stalled_images(
        self, idle: float = 20.0
    ) -> list[tuple[str, str, object, Optional[Message]]]:
        """列出「已经 ``idle`` 秒没收到新块」的图片传输（每单只报一次）。

        ★ 1.9.24（§2.165）：**只报告，不销毁** —— 占位消息留在
        ``_image_slots`` 里，对端补发迟到时仍然挂得上（那时图会迟到显示，
        比永远空白好）。返回 ``(ip, 传输号, ChunkProgress, 占位消息或 None)``。
        """
        out: list[tuple[str, str, object, Optional[Message]]] = []
        for ip, tid, prog in self._image_assembler.stalled(idle):
            slot = self._image_slots.get((ip, tid))
            if slot is None:
                slot = self._group_image_slots.get(tid)
            # ★ 1.9.26（§2.166）：把到达时序一起说清楚 —— 只报「缺 N 块」分不清
            #   「对端喷完就停」和「我们慢慢丢」。
            tm = self._image_timing.get((ip, tid))
            pace = ""
            if tm:
                span = tm[1] - tm[0]
                if span > 0.001:
                    pace = (f"，{tm[2]} 个分块在 {span:.2f} 秒内到齐"
                            f"（平均 {tm[2] / span:.0f} 块/秒）")
                else:
                    pace = f"，{tm[2]} 个分块在 1 毫秒内全部到达"
            self.log(
                f"{ip} 的图片收不全：{prog.blocks}/{prog.chunk_total} 块"
                f"（缺 {prog.missing_blocks} 块 / 缺口 {prog.describe_gaps()}，"
                f"重复 {prog.duplicates} 次{pace}，传输号 {tid}）"
            )
            out.append((ip, tid, prog, slot))
        return out

    def _handle_image_chunk(self, packet: pkt.Packet, ip: str) -> None:
        """收一块飞秋私有图片数据（``SENDIMAGE 0xC0``）。

        结构：``<头部>#`` + ``\\x00`` + ``<这一块的 JPEG 字节>``（+ 结尾 ``\\x00``）。
        收满 ``总字节数`` 就把整张图交给上层（README §2.25）。

        ⚠️ 必须从 ``packet.raw`` 拿**原始字节**：``packet.extra`` 是解码过的
        str，二进制段要么被替换成 U+FFFD、要么在 GBK 解不出来的地方断掉，
        用它拼图永远是坏的。
        """
        parts = packet.raw.split(b":", 5)
        if len(parts) < 6:
            self._image_chunk_warn(ip, "报文段数不足（<6 段）")
            return
        # ★ 分隔符宽容解析（§2.35 用户实测"收到截图只提示消息、没有图"）：
        #   原先严格要求 ``#\x00``，任何一家客户端在 ``#`` 后多/少一个 NUL
        #   都会整块被当"不是分块图片"**静默丢弃** —— 用户只看到占位消息、
        #   永远等不到图，且日志里一个字都没有。现在按 ``#`` + 任意 NUL/
        #   空白 切，并在全部失败分支留限流日志。
        head, sep, _rest = _split_chunk_payload(parts[5])
        if not sep:
            self._image_chunk_warn(ip, f"没有 # 分隔符：{parts[5][:32]!r}")
            return
        header = ImageHeader.parse(head.decode("ascii", "replace") + "#")
        if header is None:
            self._image_chunk_warn(ip, f"分块头部无法解析：{head[:40]!r}")
            return
        # ★ 1.9.26（§2.166）：记下这一单分块的到达时序，供「收不全」日志判读
        _now = time.monotonic()
        _tk = (ip, header.transfer_id)
        _tm = self._image_timing.get(_tk)
        if _tm is None:
            if len(self._image_timing) > 128:
                self._image_timing.clear()
            _tm = self._image_timing[_tk] = [_now, _now, 0]
        _tm[1] = _now
        _tm[2] += 1
        if header.offset == 0:
            # 块序号在原版里是 **1 基**（第一块 = 1），所以以前写的
            # ``chunk_index == 0`` 永不为真，"开始接收内嵌图片"这条日志
            # 从来没出现过 —— 排查收图问题时等于没有线索。
            key0 = (ip, f"img-start-{header.transfer_id}")
            if key0 not in self._image_chunk_seen:
                self._image_chunk_seen.add(key0)
                self.log(
                    f"{ip} 开始接收内嵌图片：{header.total} 字节 / "
                    f"{header.chunk_total} 块（传输号 {header.transfer_id}）"
                )
        # ★ 载荷要按"头部声明的块长度"精确取（§2.38）：不能简单地
        #   "跳过 # 后所有 NUL" —— 载荷首字节本身可能就是 0x00，会被当成
        #   分隔符吃掉，症状是"要 512 字节、只有 511"，这块永远补不上。
        skip_key = (ip, header.transfer_id)
        blob = _take_chunk_payload(
            parts[5], header.chunk_size, header.offset, self._image_skip.get(skip_key)
        )
        if header.offset == 0 and skip_key not in self._image_skip:
            inferred = _infer_chunk_skip(parts[5], header.chunk_size)
            if inferred is not None:
                if len(self._image_skip) > 128:
                    # 收不齐的图会留残留；这只是个启发值，清了重算没有副作用
                    self._image_skip.clear()
                self._image_skip[skip_key] = inferred
        if len(blob) < header.chunk_size:
            self._image_chunk_warn(
                ip,
                f"载荷不足：要 {header.chunk_size} 字节，只有 {len(blob)}",
            )
            return
        if IMAGE_ACK_MODE != "done":
            # 默认逐块回执：与原版自己作为接收方一致（实测它每收一包回一个）。
            # ⚠️ 1.9.24 曾把这里挪到"收齐才回"，真机证明**没用**反而可能卡住
            #    发送端窗口（见 IMAGE_ACK_MODE 的注释）。
            self._ack_image_chunk(ip, header.transfer_id)
        data = self._image_assembler.feed(ip, header, blob)
        if data is None:
            return
        self.log(f"{ip} 的内嵌图片已收齐（{len(data)} 字节，传输号 {header.transfer_id}）")
        if IMAGE_ACK_MODE == "done":
            # 只为 ``LINX_IMG_ACK=done`` 的对照实验保留：收齐时补一个回执。
            self._ack_image_chunk(ip, header.transfer_id)
        self._image_skip.pop(skip_key, None)
        # ★ 1.9.17/1.9.18：原版发群图时**不一定**带单播 SENDMSG 占位
        #   （v163 真机日志：23:13:35 只有组播占位 + 0xC0 分块，没有
        #   "预告了一张图片"）。这里统一回查群通道登记的槽位；若单播占位
        #   抢先登记、或组播标记里的 tid 与分块头 tid 不一致，
        #   ``lookup_image_slot`` 会按群优先把图归位（§2.157 / §2.158）。
        slot = self.lookup_image_slot(ip, header.transfer_id)
        if self.on_inline_image_data:
            self.on_inline_image_data(ip, data, header.transfer_id, slot)

    def _image_chunk_warn(self, ip: str, why: str) -> None:
        """分块图解析失败时**限流**记一次日志（同一对端同一原因只记一次）。

        以前这些分支全部静默 return —— 用户只能看到"收到一条消息"，图永远
        不出现，日志也没有任何线索（§2.35 用户实测）。
        """
        key = (ip, why.split("：")[0])
        if key in self._image_chunk_seen:
            return
        self._image_chunk_seen.add(key)
        self.log(f"{ip} 的图片分块无法解析（{why}）—— 已忽略该块")

    def _ack_image_chunk(self, ip: str, transfer_id: str) -> None:
        """回一个 ``SENDIMAGEACK(0xC1)``。

        原版**收不到回执就把整张图重发**（实测发 3 遍、1929 个数据报）。
        每个数据报回一个是最省事的做法 —— 原版自己也是这么干的
        （实测发 51 个包收到 51 个回执）。回执失败不影响收图，静默即可。
        """
        p = self._build(
            Command.SENDIMAGEACK,
            sender_name=self.user_name,
            sender_host=self.host_name,
            extra=make_ack(transfer_id),
            peer_ip=ip,
        )
        self._send_to(ip, self._wire(p, ip))

    def _handle_sendmsg(self, packet: pkt.Packet, ip: str) -> None:
        # 发消息的同时也意味着对方在线，先更新对端表
        self._upsert_peer(packet, ip)

        segments = packet.extra_segments()
        raw = segments[0] if segments else ""
        # 飞秋会在正文尾部追加 ``\r{/font;...;}``（私有富文本标记），
        # 详见 linx/protocol/richtext.py。这里一次解析到位：
        # ``text`` 只留干净正文，``rich_source`` 保留原文以便重放样式。
        text, font = rt.decode_body(raw)
        # 图片占位标记 ``/~#><传输号><B~``：原版先发这条消息、再发分块数据。
        # 把标记摘掉（正文里其余文字照常保留），并记下"传输号 → 这条消息"的槽位。
        image_tid, text = split_marker(text)
        attachments: list[Attachment] = []
        if packet.option_flags & int(Option.FILEATTACHOPT) and len(segments) > 1:
            attachments = decode_attachments(segments[1])
            if attachments:
                # ★ 联调诊断：附件字段的**进制 / 字段数 / 属性**各家不同，
                # 出问题时光看解析结果查不出来（"原版的文件夹被我们当成文件"
                # 就是这么卡住的，§2.46）。把对端**原文**留一行日志，
                # 一次实测就能对出差异。
                self.log(
                    f"收到 {ip} 的附件邀约：命令 {packet.command_id} "
                    f"选项 {packet.option_flags:#x} 原文 {segments[1][:300]!r}"
                )

        # 内嵌图片的判定：**正好一个图片附件 + 没有正文**（老客户端/我们自家
        # 走 TCP 通道发图时用的约定）。0xC0 那条路不经过这里 —— 它在 dispatch
        # 里就被 `_handle_image_chunk` 接走了（分块 JPEG，见 README §2.25）。
        inline_image = bool(attachments) and looks_like_inline_image(
            attachments, text
        )
        if attachments:
            kind = MessageKind.IMAGE if inline_image else MessageKind.FILE
        else:
            kind = MessageKind.IMAGE if image_tid else MessageKind.TEXT
        msg = Message(
            peer_ip=ip,
            peer_name=packet.sender_name,
            peer_host=packet.sender_host,
            text=text,
            direction=Direction.IN,
            kind=kind,
            state=MessageState.ACKED,
            packet_no=packet.packet_no,
            attachments=attachments,
            rich_source=raw if font is not None else "",
            font_family=font.family if font is not None else "",
            font_size=round(font.point_size) if font is not None else 0,
            font_color=font.qss_color if font is not None else "",
            # ★ 「多人发送」（§2.144）：原版「与多人对话」群发时置
            #   ``MULTICASTOPT (0x800)``，收端据此在消息头后面补 `` (多人发送)``。
            multicast=bool(packet.option_flags & int(Option.MULTICASTOPT)),
        )

        if image_tid:
            # 分块数据随后就到；收齐时往**这条**消息上挂图（见 _handle_image_chunk）
            self._image_slots[(ip, image_tid)] = msg
            # 收不全的占位会一直留着等补发，表不能无限涨（§2.165）
            if len(self._image_slots) > 128:
                self._image_slots.pop(next(iter(self._image_slots)))
            self.log(f"{ip} 预告了一张图片（传输号 {image_tid}），等分块数据")

        if attachments:
            if inline_image and self.on_inline_image:
                self.on_inline_image(ip, attachments, packet.packet_no)
            elif self.on_file_request:
                self.on_file_request(ip, attachments, packet.packet_no)

        # 自动回复（飞秋"使用自动回复"，带 AUTORETOPT 防乒乓）
        if self.auto_reply and not (packet.option_flags & int(Option.AUTORETOPT)):
            peer = self.peers.get(ip)
            if peer is not None:
                self._send_auto_reply(peer)

        if self.on_message:
            self.on_message(msg)

    def _handle_recvmsg(self, packet: pkt.Packet, ip: str) -> None:
        """收到回执：把对应消息标记为已送达。

        注意用 ``extra_scalar`` 而不是 ``extra.strip()``：飞秋回的附加段是
        ``b'<报文号>\\x00'``，带尾随 NUL，直接 ``int()`` 会失败。
        """
        try:
            acked_no = int(packet.extra_scalar or "0")
        except ValueError:
            return
        with self._peers_lock:
            entry = self._pending_acks.pop((ip, acked_no), None)
        if entry is None:
            return
        msg, _sent_at = entry
        msg.state = MessageState.ACKED
        msg.error = ""
        if self.on_message:
            # 用同一个对象通知上层刷新状态
            self.on_message(msg)

    def _handle_readmsg(self, packet: pkt.Packet, ip: str) -> None:
        """对方已读。"""
        try:
            read_no = int(packet.extra_scalar or "0")
        except ValueError:
            return
        if self.on_message_read:
            self.on_message_read(ip, read_no)
        self.log(f"{ip} 已读消息 #{read_no}")

    def _handle_getinfo(self, packet: pkt.Packet, ip: str) -> None:
        """对方索取版本信息 -> 回 SENDINFO。"""
        p = self._build(
            Command.SENDINFO,
            sender_name=self.user_name,
            sender_host=self.host_name,
            extra=self.version_string,
            peer_ip=ip,
        )
        self._send_to(ip, self._wire(p, ip))

    def _handle_sendinfo(self, packet: pkt.Packet, ip: str) -> None:
        """收到对方版本信息，记到对端表（飞秋"显示对方版本号"）。"""
        peer, _ = self._upsert_peer(packet, ip)
        text = packet.extra_scalar
        if text:
            peer.version = text
            if self.on_peer_updated:
                self.on_peer_updated(peer)

    def _handle_knock(self, packet: pkt.Packet, ip: str) -> None:
        self._upsert_peer(packet, ip)
        msg = Message(
            peer_ip=ip,
            peer_name=packet.sender_name,
            peer_host=packet.sender_host,
            direction=Direction.IN,
            kind=MessageKind.KNOCK,
            packet_no=packet.packet_no,
        )
        if self.on_message:
            self.on_message(msg)

    def _handle_typing(self, packet: pkt.Packet, ip: str, typing: bool) -> None:
        if self.on_typing:
            self.on_typing(ip, typing)

    def _on_group_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        """处理一条**组播群报文**（原版通道 ``0x400023``，§2.89）。

        与单播报文的差别：
          * 格式是飞秋私有封套，不走 :class:`~linx.protocol.packet.Packet`；
          * 载荷是 Blowfish-CBC 密文，密钥就在报文自己的 Ver 段里；
          * 原版按 ``(发送方, gid, seq)`` 去重，重复的直接丢 —— 我们照做，
            否则逐网卡发送/多网卡接收会让群里出现多条一模一样的消息。
        """
        ip = addr[0]
        # ★ 1.8.38（§2.126）：记下「这台机器此刻在群里说话」，刷新时用来补
        #   群成员表里过期的静态 IP。本机自己组播的回声也记在本机 IP 上，
        #   由 engine 按 ``_local_ips`` 过滤，不会把自己当成对端。
        self._group_active_ips[ip] = time.monotonic()
        self._remember_peer_mac(ip, data)
        # ★ 1.8.10 全量抓包（诊断开关）：群通道的每一条都先留原件。
        #   不在这里排自己的回声 —— 诊断时"我发了什么"和"对端回了什么"同等
        #   重要，文件名里有命令号与长度，复盘时一眼能分开。
        self._capture_datagram("grp", data, addr)
        # ★ 1.8.8 取证先行：0x9A / 0xAC **无论能否解开**都先留完整 UDP 原件。
        #   1.8.7 把明文头形状不同的 0xAC 判成 None 后连样本都没落盘，
        #   结果原版私有清单格式永远取不到证据（§2.94）。命令号在包头里，
        #   不需要解密就能拿到。
        cmd = gmsg.group_command_of(data)
        # ★ 1.8.32：**「刷新后的等待期」里收到的每条群报文都留一行**。
        #   用户点一次「刷新」，我们 0x9A×4 + 0x94×1 全发出去了，然后日志里
        #   一片空白 ——"原版没回"和"原版回了但没记"分不开（`0xCC` 群水位是
        #   静默处理的，`0xC6` 成员心跳也一样）。开一个 8 秒窗口，期间任何群
        #   报文都记一行；窗口外一律不记，免得心跳把日志刷满。
        if time.monotonic() < self._group_wait_until:
            self.log(
                f"群共享等待期：收到 0x{cmd & 0xFF:02X} 来自 {ip} {len(data)} 字节"
            )
        # ★ 1.8.35（§2.123）：把对端 ``0x9A`` 的**原始载荷**记下来，稍后原样重放。
        #   我们解不开它（密钥拿不到），但它自己解自己一定没问题 —— 于是"向原版
        #   要清单"这件事，绕开了密钥这道墙。
        if cmd == gmsg.CMD_GROUP_SHARE_REQ and 24 <= len(data) <= 512:
            payload = gmsg.group_share_raw_payload(data)
            if payload and not self._is_own_group_datagram(data):
                if self._share_req_payload.get(ip) != payload:
                    self._share_req_payload[ip] = payload
                    self.log(
                        f"已记下 {ip} 的 0x9A 载荷 {len(payload)} 字节（回声重放用）"
                    )
                # ★ 1.8.36（§2.124）：**趁它窗口开着立刻回一条重放**。
                #   v136 真机日志：23:18:35 原版发 0x9A，用户 23:19:33 才点刷新
                #   ⇒ 隔 58 秒，原版「群共享文件」窗早就不在活动态了。它对我们
                #   用自己那段密文重放的请求零回应（连 0xCC 都没有），最合理的
                #   解释就是它只在自己主动问清单的那几秒里处理 0x9A。
                self._replay_share_request_now(ip, payload)
        if cmd in (
            gmsg.CMD_GROUP_SHARE_REQ,
            gmsg.CMD_GROUP_SHARE_ANSWER,
            gmsg.CMD_GROUP_SHARE_DOWNLOAD,
            gmsg.CMD_GROUP_SHARE_LIST,
            gmsg.CMD_GROUP_INFO_ANSWER,
        ):
            # ★ 1.8.9：**先排掉自己的回声**。组播会把本版刚发出去的 0x9A/0xAC
            #   原样收回来，1.8.8 无条件落盘 ⇒ unknown_cmd 里全是自己的
            #   FQGS1 JSON（用户实测 4 份 0xAC 全是本机发的），真样本反而被挤掉。
            if not self._is_own_group_datagram(data):
                self._dump_unknown(cmd, data, ip)
        msg = gmsg.parse_datagram(data)
        if msg is None:
            # ★ 1.8.16（§2.104）：``0x9A`` **解不开也要盲答**。
            #   原版用本机一个不透明字段加密 0x9A，我们解不出 gid，但它"想看清单"
            #   这件事从命令号就看得出来。这里不再要求解密成功，直接通知上层
            #   按来源 IP 回一份 0x9B —— 否则原版的群共享窗永远空白。
            if cmd == gmsg.CMD_GROUP_SHARE_REQ:
                if not self._is_own_group_datagram(data) and self._share_ping_allowed(ip):
                    self._fire(self.on_group_share_ping, ip)
                return
            # ★ 不是群消息 ⇒ 可能是**加群邀请**（0xC5 / 0xC9，§2.90）。
            #   这两条命令的封套第 6 段同样是密文头长度（24 / 32），所以会先进
            #   到这个分支再被 `parse_datagram` 判成 None —— 2026-11-06 之前这里
            #   直接 return，现象就是"别人邀请我加群，本版一声不响"。
            self._try_group_invite(data, addr)
            return
        # ★ 1.9.92（§2.255）：``0xC8`` **不能**按封套 MAC 当"自己的回声"丢掉。
        #   退群通知的封套 MAC 按原版语义是**离开那个人**的（§2.106 两处 MAC
        #   逐字节相同）。群主踢人时，发和被踢的是两台机器：被踢者收到那条
        #   0xC8 的 key 正好**就是它自己的 MAC** —— 在这里被当成回声丢掉后，
        #   引擎永远看不到"我被踢了"，群还在、还继续发 C6（用户实测 deepos
        #   虚机就是这个现象）。普通群消息/邀请仍按原规则丢回声。
        if msg.command != gmsg.CMD_GROUP_LEAVE and self._is_own_group_key(msg.key):
            return          # 自己的回声（原版同样这么丢，§2.89 规则 c）

        # ★★ 1.8.21：``0xC9``（群资料完整版）**能被 `parse_datagram` 解开** ——
        #   它的明文头恰好也是 `QUNMSGMARK#<gid>#`，于是被解成一条
        #   ``kind='empty'`` 的群消息，走不到上面"解不开 ⇒ 试邀请"那一支，
        #   邀请就这样被当成空心跳静默丢掉。
        #
        #   实测（`_ref/invite_capture/`）：724 字节的 ``0x00C5`` 解得开、能弹框，
        #   而 732 字节的 ``0x00C9`` 直接被吞 —— **同一个"发送加群邀请"动作，
        #   原版只要用的是 C9 就全哑**。用户实测"原版重新邀请进 tt11，复刻版
        #   没反应"，而新建 tt12 能收到，就是这个原因（两次用的命令号不同）。
        #   放在 `on_group_seq` 之前：邀请的 seq 是发送方的 GetTickCount，
        #   不该拿去抬高群水位。
        if (msg.command & 0xFF) in (ginv.INVITE_BASE, ginv.INVITE_FULL_BASE):
            # ★ 1.8.25（§2.115 ⑤）：``0x2000C9`` 一个命令号**两种用途** ——
            #   带群资料的是"加群邀请"（724~732 字节，seq 是 GetTickCount，
            #   **不能**拿去抬高群水位），不带正文的是**群心跳**（原版进群后
            #   每 4 秒一条，载荷只有 32 字节密文）。以前一律当邀请吞掉，
            #   心跳的 seq 就再也学不到 —— 判据用"正文是否为空"把它分开。
            if not msg.text:
                self._fire(self.on_group_seq, msg.gid, msg.seq)
            self._try_group_invite(data, addr)
            return

        # 心跳/空正文/键交换也要报 seq：它们和文本共用同一套编号，是"群水位"的
        # 最便宜来源。放在文本过滤**之前**，否则本版永远学不到别人的水位。
        self._fire(self.on_group_seq, msg.gid, msg.seq)
        # ★ 1.8.7 群共享清单（§2.93）：``0x9A`` 请求 / ``0xAC`` 清单也走这条
        #   群通道，但既不是聊天文本也不是成员上报。必须在"不是文本就丢"之前
        #   分流 —— 它们解出来是 kind='share'，放后面会被静默吃掉。
        #   1.8.8：``0xAC`` 的明文头是 ``QUNMSGMARK#<gid>#``（无 ``_seq``），
        #   现在由 ``parse_share_plaintext()`` 单独解，不会再整包判成 None。
        if msg.command == gmsg.CMD_GROUP_SHARE_REQ:
            self._fire(self.on_group_share_request, msg.gid, msg.key, ip)
            return
        # ★ 1.8.15（§2.103）：``0x9A`` 的答复是 **``0x9B``**，不是 ``0xAC``。
        #   载荷 ``<gid>**<清单>``，解出来同样是 kind='share'。
        if msg.command == gmsg.CMD_GROUP_SHARE_ANSWER:
            # ★ 1.8.26（§2.116）：应答的封套 MAC 改成了 ``primary_mac()``
            #   （原版按成员表认人，见 :meth:`send_group_share_list`），
            #   所以上面那条"key == 群身份串就丢回声"已经盖不住它了。
            #   组播/回环会把我们刚发出去的那份原样收回来，不过滤就会出现
            #   "自己的共享被当成别人的再列一遍"（清单直接翻倍）。
            if self._is_own_group_key(msg.key):
                return
            # ★ 1.8.30：**收到就留一行**。查"原版到底答没答"时，这一行是硬证据；
            #   以前只有"解不出来"才落盘，解出来了反而一声不吭。
            self.log(f"群共享报文【收】0x9B 来自 {ip} {len(data)} 字节")
            if msg.plain and not msg.text.startswith(gmsg.GROUP_SHARE_MARK):
                # 不是本版的 ASCII 清单 ⇒ 原版自己的清单格式，把**解密后的明文**
                # 也存一份，拿到样本后就能直接定案（§2.103 遗留项）。
                self._dump_group_share_plain(msg.plain, ip)
            self._fire(self.on_group_share_list, msg.gid, msg.key, ip, msg.text)
            return
        if msg.command == gmsg.CMD_GROUP_SHARE_LIST:
            if msg.plain and not msg.text.startswith(gmsg.GROUP_SHARE_MARK):
                # 不是本版 ASCII 清单 ⇒ 原版二进制格式，把**解密后的明文**
                # 也存一份，拿到样本后就能直接定案结构（§2.94）。
                self._dump_group_share_plain(msg.plain, ip)
            self._fire(self.on_group_share_list, msg.gid, msg.key, ip, msg.text)
            return
        if msg.command == gmsg.CMD_GROUP_SHARE_DOWNLOAD:
            # ★ 1.8.26（§2.117）：群里有人要下载我们共享的条目（``<gid>**2_10:24``）。
            #   载荷里没有文件名，只有「序号_时:分」，得回查 0x9B 里同一序号那条。
            self._fire(self.on_group_share_download, msg.gid, msg.text, ip)
            return
        # ★ ``0xC6``（198）会被 ``parse_datagram`` 解成一条 ``kind='empty'``
        #   的群消息（密文头确实是 ``QUNMSGMARK#…``），但它是**群成员身份上报**，
        #   不是心跳。必须在"不是文本就丢"之前转去邀请/上报分流 —— 否则原版
        #   每 5 秒一轮的 C6 全被吃掉，群窗口永远只有自己（§2.90 ⑪）。
        if msg.command == ginv.PRESENCE_CMD:
            self._try_group_invite(data, addr)
            return
        # ★ 1.8.12 群成员退群通知（``0xC8``）：明文是
        #   ``(主机名)(MAC) 离开了此群.``。它和群文本共用同一套封套与
        #   ``QUNMSGMARK`` 头，所以 ``parse_datagram`` 解得出来（kind='text'），
        #   唯一认不出它的地方就是下面那句"命令号不是 0x400023 就丢" ——
        #   用户看到的现象是"有人退群了，本版一声不响、成员表里还挂着"。
        if msg.command == gmsg.CMD_GROUP_LEAVE:
            # 同一条通知会被组播/逐网卡重复投递，必须和文本走同一套去重，
            # 否则群里会连出好几行"某某离开了此群"。
            if self._group_seen_once(msg.key, msg.gid, msg.seq):
                self._fire(
                    self.on_group_member_leave,
                    msg.gid, msg.seq, ip, msg.key, msg.text,
                )
            return
        if msg.command != gmsg.CMD_GROUP_TEXT or msg.kind != "text":
            return          # 心跳/空正文/键交换，本版不显示

        if not self._group_seen_once(msg.key, msg.gid, msg.seq):
            return

        self._fire(self.on_group_wire, msg, ip)

    @property
    def share_ip(self) -> str:
        """本机对外**首选**的 IPv4（群共享「来自于」列要显示它）。

        原版那一列的形状是 ``显示名(主机名)IP(昵称)``，实证
        ``PC(PC-DEV2)172.24.16.1(PC)`` —— 挑 IP 的规则就是"第一个
        非回环、非链路本地的地址"，``sorted`` 下 ``172.24.16.1`` 排在
        ``192.168.1.17`` 前面，与原版显示一致。
        """
        for ip in sorted(getattr(self, "_local_ips", None) or ()):
            if ip.startswith("127.") or ip.startswith("169.254."):
                continue
            return ip
        return ""

    def _is_own_group_key(self, mac: str) -> bool:
        """封套里的 MAC 是不是"我们自己"（群身份串或真网卡，两个都算）。

        ★ 1.8.29：群消息封套改成 ``primary_mac()`` 之后，只认群身份串会把
          自己的消息当成别人发的（群里自己那两条重复出现）。两个都认。
        """
        value = (mac or "").upper()
        if not value:
            return False
        own = {(self._group_mac or "").upper(), (primary_mac() or "").upper()}
        own.discard("")
        return value in own

    def _share_ping_allowed(self, ip: str, interval: float = 0.35) -> bool:
        """同一个对端的 ``0x9A`` 盲答节流：``interval`` 秒内只答一次（§2.104）。

        原版点一次「刷新」会连发好几条 ``0x9A``（多网卡重复投递），不节流就会
        甩一串同样的 ``0x9B`` 回群里。

        ★★ 1.8.29：**以前这里是 5 秒，把用户每一次「刷新」都吃掉了**。
          原版刷新会先把表格清空再等应答，5 秒窗口内的第二次刷新我们一声不吭
          ⇒ 原版那边"清空后没人答" = 空白。用户报的"原版刷新几下就看不见
          复刻版的共享"就是这个（2026-11-14）。现在只挡**同一次刷新的重复投递**
          （毫秒级），每一次刷新都答。
        """
        now = time.time()
        last = self._share_ping_at.get(ip, 0.0)
        if now - last < interval:
            return False
        self._share_ping_at[ip] = now
        if len(self._share_ping_at) > 256:
            for k, t in list(self._share_ping_at.items()):
                if now - t > 300:
                    self._share_ping_at.pop(k, None)
        return True

    def _group_seen_once(self, key: str, gid: str, seq: int) -> bool:
        """``(发送方, 群, seq)`` 是第一次见就返回 ``True`` 并记账。

        ★ 原版按这个三元组去重，我们照做 —— 组播在多网卡机器上会被重复投递，
        不去重就是"同一句话显示两遍"（§2.89）。
        """
        k = (str(key).upper(), gid, seq)
        now = time.time()
        with self._group_seen_lock:
            if k in self._group_seen:
                return False
            self._group_seen[k] = now
            if len(self._group_seen) > 4096:
                stale = [kk for kk, t in self._group_seen.items() if now - t > 600]
                for kk in stale:
                    self._group_seen.pop(kk, None)
                while len(self._group_seen) > 4096:
                    self._group_seen.pop(next(iter(self._group_seen)))
            return True

    def _try_group_invite(self, data: bytes, addr: tuple[str, int]) -> None:
        """把一条私有报文当**加群邀请**再试一次解析（``0xC5`` / ``0xC9``，§2.90）。

        只在 :meth:`_on_group_datagram` 里"不是群消息"那一支调用。

        ★ 为什么邀请和群消息挤在同一套封套里：两者用的是同一份"私有封套 +
        Blowfish"，只是**载荷形状**不同 —— 群消息是 ``QUNMSGMARK#…`` 开头、
        整段都是密文；邀请是**密文头 + 明文群资料**。封套第 6 段写着密文头
        长度（群消息 24/32，邀请 24/32，``0xCD`` 是 0），所以光看封套分不开，
        必须看命令号 + 试着解。

        ★ 判断顺序是"先按群消息试，失败再按邀请试"：群消息量大（每秒几条心跳），
        让它们走第一次就能命中的快路径，邀请才走这条慢路径。
        """
        parts = data.split(b":", 5)
        if len(parts) < 6:
            return
        try:
            cmd = int(parts[4])
        except ValueError:
            return
        # ★ ``0xC6``（198）是**群成员身份上报**，载荷只有 32 字节密文头，
        #   没有 617 字节群资料，``parse_invite`` 解不出来。它和 C5/C9 挤在
        #   同一套私有封套里，会一起走到这个分支 —— 必须先于邀请分出去。
        if (cmd & 0xFF) == ginv.PRESENCE_BASE:
            self._try_group_presence(parts, addr)
            return
        if (cmd & 0xFF) not in (ginv.INVITE_BASE, ginv.INVITE_FULL_BASE):
            return
        segs = parts[0].split(b"#")
        if len(segs) < 3:
            return
        mac = segs[2].decode("ascii", "replace").strip()
        # 自己的回声：Ver 段里写的就是本机群身份（原版同样这么丢，§2.89 规则 c）。
        # ★ 1.8.22：邀请现在用**真网卡** MAC 发，回声判据也要跟着认它 ——
        #   否则本机发出的邀请若被回环投递回来，会自己弹自己的框。
        own = {(self._group_mac or "").upper(), (primary_mac() or "").upper()}
        own.discard("")
        if not mac or mac.upper() in own:
            return
        head_len: Optional[int]
        try:
            head_len = int(segs[5])
        except (IndexError, ValueError):
            head_len = None
        invite = ginv.parse_invite(parts[5], mac.encode("ascii"), head_len or None)
        if invite is None:
            # ★ 1.8.22：提到 INFO。这是"对方明明邀请了、本版没反应"的第二大
            #   嫌疑（第一大是弹框没到前台）。只留 debug 时用户贴日志根本看不到。
            # ★ 1.9.67（§2.221）：带上前 24 字节 hex —— 2026-12-04 那次收到
            #   ``cmd=0xA000C5``（717 字节）解析失败，光看命令号判不出是
            #   "形状不同"还是"加密了"，有 hex 才能和 `_ref/invite_capture`
            #   里的明文样本逐字节比。
            self.log(
                f"邀请报文解析失败（cmd=0x{cmd:X}，{len(data)} 字节，来自 {addr[0]}）"
                f" 头部 hex={data[:24].hex()}"
            )
            return
        # ★★ 1.8.24（§2.112）：**群主就是我自己**的邀请一律丢掉。
        #   用户实测：复刻版建群 → 邀请原版 → 原版进群后，**反过来又给复刻版
        #   发了一条入群邀请**，于是复刻版弹框问"XX 邀请你加入群 tt113"——
        #   而那个群本来就是复刻版自己建的。
        #   判据只能是载荷里的 ``owner_mac``：原版把我们发的那条邀请原样回灌
        #   （或按群资料重发），发送方 MAC 换成了它自己的，所以上面那条
        #   "回声按 MAC 挡"根本挡不住。自己建的群不需要别人邀请。
        mine = (primary_mac() or "").upper()
        if mine and (invite.owner_mac or "").upper() == mine:
            self.log(
                f"忽略加群邀请：群「{invite.name}」({invite.number}) 的群主是本机"
                f"（来自 {addr[0]}，cmd=0x{cmd:X}）"
            )
            return
        # ★ 必须去重：原版同一条邀请是**每 4 秒重发一次、连发 10 次**（§2.90 抓包），
        #   不去重的话用户会被弹十次框。
        #
        # ★★ 1.8.21：键从 ``(群标识, seq)`` 改成**只用群标识 + 时间窗口**。
        #   原来按 seq 去重是错的：一次邀请动作里 ``0xC5`` 和 ``0xC9`` 是两个
        #   包、**seq 不同**（实测 57727121 / 57727163），修好"C9 被吞"之后就
        #   会连弹两个框。同一个人对同一个群，一个窗口内只该问一次。
        key = invite.wire_gid
        now = time.time()
        with self._invite_seen_lock:
            last = self._invite_seen.get(key, 0.0)
            if now - last < INVITE_DEDUPE_SECONDS:
                # ★ 1.8.22：被挡也要留痕。用户报"没反应"时，日志里必须能
                #   分清是"根本没收到"（连这行都没有）、"收到了但被去重挡了"
                #   （有这行）、还是"收到也解析了、弹框没到前台"（有下面那条
                #   "收到加群邀请"但没有框）。以前这三种在日志里长得一模一样。
                self.log(
                    f"加群邀请被去重挡掉：群「{invite.name}」({invite.number}) "
                    f"来自 {addr[0]}，距上次 {now - last:.1f} 秒"
                    f"（窗口 {INVITE_DEDUPE_SECONDS:.0f} 秒）"
                )
                return
            self._invite_seen[key] = now
            if len(self._invite_seen) > 256:
                stale = [
                    k for k, t in self._invite_seen.items()
                    if now - t > INVITE_DEDUPE_SECONDS
                ]
                for k in stale:
                    self._invite_seen.pop(k, None)
                while len(self._invite_seen) > 256:
                    self._invite_seen.pop(next(iter(self._invite_seen)))
        self.log(
            f"收到加群邀请：群「{invite.name}」({invite.number}) 来自 {addr[0]}"
            f"（cmd=0x{cmd:X}，正在弹框）"
        )
        self._fire(self.on_group_invite, invite, addr[0])

    def _try_group_presence(
        self, parts: list[bytes], addr: tuple[str, int]
    ) -> None:
        """解析 ``0xC6`` 群成员身份上报，上报给引擎（§2.90 ⑪）。

        报文形状：``1_lbt6_0#…#<MAC>#0#0#32#4000#9:no:nick:host:198:<32B密文>0``，
        密文头用发送方 MAC 解开是 ``QUNMSGMARK#<gid>_<seq>#``。
        """
        segs = parts[0].split(b"#")
        if len(segs) < 3:
            return
        mac = segs[2].decode("ascii", "replace").strip().upper()
        #: ★ 两个身份都要挡：发的时候用真 MAC，群身份是内部去重用的，
        #:   本机多网卡 + 组播回环会让自己的 C6 又绕回来（§2.89 规则 c）。
        if not mac or mac in (primary_mac().upper(), (self._group_mac or "").upper()):
            return
        hit = ginv.parse_presence(parts[5], mac.encode("ascii"))
        if hit is None:
            return
        gid, seq = hit
        key = (gid, seq)
        now = time.time()
        with self._invite_seen_lock:
            if key in self._invite_seen:
                return
            self._invite_seen[key] = now
            if len(self._invite_seen) > 256:
                stale = [k for k, t in self._invite_seen.items()
                         if now - t > 3600]
                for k in stale:
                    self._invite_seen.pop(k, None)
                while len(self._invite_seen) > 256:
                    self._invite_seen.pop(next(iter(self._invite_seen)))
        self._fire(self.on_group_presence, gid, seq, addr[0], mac)

    def _fire(self, fn, *args) -> None:
        """安全调用一个**可选**回调：没注入就跳过，抛异常只记日志。

        为什么需要它：这几条是本版私有命令，处理器跑在 UDP 接收线程里，
        上层（引擎/界面）出错时**不能**把收包循环带崩 —— 一崩就整机离线。
        """
        if fn is None:
            return
        try:
            fn(*args)
        except Exception:  # noqa: BLE001 - 故意兜住，见 docstring
            log.exception("回调 %s 执行失败", getattr(fn, "__name__", fn))

    # ---- 文件传输协商 ----

    def _handle_getfiledata(self, packet: pkt.Packet, ip: str) -> None:
        """对方请求某个文件的数据。

        附加段格式：``<报文号>:<文件号>[:<偏移>]``
        """
        req = self._parse_file_request_for(ip, packet.extra)
        if req is None:
            return
        packet_no, file_id, offset = req
        if self.on_transfer_request:
            self.on_transfer_request(ip, packet_no, file_id, "file")

    def _handle_getdirfiles(self, packet: pkt.Packet, ip: str) -> None:
        """对方请求文件夹清单。"""
        req = self._parse_file_request_for(ip, packet.extra)
        if req is None:
            return
        packet_no, file_id, _ = req
        if self.on_transfer_request:
            self.on_transfer_request(ip, packet_no, file_id, "dir")

    def _handle_releasefiles(self, packet: pkt.Packet, ip: str) -> None:
        """对方宣告放弃接收，清理发送侧资源。"""
        req = self._parse_file_request_for(ip, packet.extra)
        if req is None:
            return
        _, file_id, _ = req
        with self._peers_lock:
            self._outgoing_files.pop((ip, file_id), None)
        self.log(f"{ip} 释放文件号 {file_id:#x}")

    def _parse_file_request_for(
        self, ip: str, extra: str
    ) -> Optional[tuple[int, int, int]]:
        """解析文件请求，并把文件号对齐到**我们真正登记过**的那一个。

        规范说 ``GETFILEDATA`` 附加段里的报文号/文件号/偏移量"全为十六进制"，
        但我们发出去的附件清单里文件号是**十进制**（飞秋的 ``%d``）。
        对端原样回显时进制就可能对不上，于是"哪种读法能在
        ``_outgoing_files`` 里查到"就是准的 —— 这比猜进制可靠。
        """
        req = self._parse_file_request(extra)
        if req is None or not ip:
            return req
        packet_no, file_id, offset = req
        with self._peers_lock:
            if (ip, file_id) in self._outgoing_files:
                return req

        fields = (extra or "").replace("\x00", "").strip().split(":")
        if len(fields) >= 2:
            try:
                dec = int(fields[1], 10)
            except ValueError:
                dec = None
            if dec is not None and dec != file_id:
                with self._peers_lock:
                    if (ip, dec) in self._outgoing_files:
                        self.log(
                            f"文件号 {fields[1]!r} 按十进制读作 {dec}"
                            f"（十六进制读法 {file_id} 未登记），已采用十进制"
                        )
                        return packet_no, dec, offset
        return req

    @staticmethod
    def _parse_file_request(extra: str) -> Optional[tuple[int, int, int]]:
        """解析 ``<报文号>:<文件号>[:<偏移>]``。

        先去掉所有 NUL：对端（含飞秋）常在附加段末尾补 ``\\x00``，
        留着会让 ``int()`` 直接失败，表现为"文件协商无响应"。
        """
        parts = (extra or "").replace("\x00", "").strip().split(":")
        if len(parts) < 2:
            return None
        try:
            packet_no = int(parts[0])
            file_id = int(parts[1], 16)
            offset = int(parts[2]) if len(parts) > 2 and parts[2] else 0
        except ValueError:
            return None
        return packet_no, file_id, offset

    # ---- 注册待发送文件，供传输层取用 ----

    def register_outgoing_file(self, ip: str, attachment: Attachment, local_path: str) -> None:
        """登记"我准备发给对方"的文件，供对方请求时定位。"""
        with self._peers_lock:
            self._outgoing_files[(ip, attachment.file_id)] = local_path

    def lookup_outgoing_file(self, ip: str, file_id: int) -> Optional[str]:
        with self._peers_lock:
            return self._outgoing_files.get((ip, file_id))

    # ------------------------------------------------------------------
    # 附加段构造 / 解析
    # ------------------------------------------------------------------

    def _build_entry_extra(self, absence: int) -> str:
        """构造上线/状态广播的附加段。

        飞秋约定（[OBS]）：``用户名 \\0 登录名 \\0 分组名 \\0 状态码``；
        老客户端读到多余分段会忽略，因此这样构造对双方都安全。
        """
        return "\x00".join(
            (self.user_name, self.login_name, self.group, str(absence))
        )

    def _build_extension_segment(self) -> str:
        """构造 SENDMSG 的扩展分段（个性签名 / 版本 / 登录名）。"""
        return "\x00".join((self.signature, self.login_name, self.group))

    def _parse_entry_extra(
        self, packet: pkt.Packet, *, entry_extra: bool = False
    ) -> tuple[str, str, str, str, str, str, Optional[int]]:
        """解析附加段里的飞秋扩展字段。缺失时返回空串。

        :param entry_extra: 附加段确实是身份扩展段（见 ``_upsert_peer``）。

        ★★ 2026-11-11（用户实测，1.8.20）：**昵称只能从身份扩展段里取**。

        原来这里是"只要附加段第 1 段非空、且和报文头的名字不一样，就当用户名"。
        可飞秋把**几乎所有命令**的附加段都用来装业务载荷，于是：

        * ``0xCC``（群水位）载荷是 ``000000c6|15235767#`` ⇒ 好友昵称被改成这串，
          聊天窗标题变成 ``000000c6|15235767#(PC-PEER)``、右侧「对方资料-
          用户名」也是它（用户报的"标题栏乱码"就是它）；等下一轮 ``BR_ENTRY``
          （60 秒）把名字改回来又正常，所以表现为"过一会儿自己好了"；
        * ``SENDMSG`` 的附加段是**消息正文** ⇒ 每收一条聊天就把昵称改成那句话。

        判据用"段数 ≥ 2"再兜一道：真正的身份扩展段至少有
        ``用户名\\0登录名`` 两段；而 ``0xCC`` 载荷、密码串、``序号_HH:MM``
        这类业务载荷都没有 ``\\0``，是单段。两层都满足才认。
        """
        name = packet.sender_name
        host = packet.sender_host
        login = group = signature = version = ""
        absence: Optional[int] = None

        segments = packet.extra_segments()
        if entry_extra and len(segments) >= 2 and segments[0] and segments[0] != name:
            # 飞秋把用户名（昵称）放在身份扩展段第 1 段，报文头那个可能只是登录名
            name = segments[0]
        if entry_extra and len(segments) > 1:
            login = segments[1]
        if entry_extra and len(segments) > 2:
            group = segments[2]
        if entry_extra and len(segments) > 3:
            try:
                absence = int(segments[3])
            except ValueError:
                signature = segments[3]

        if packet.option_flags & int(Option.ABSENCEOPT) and absence is None:
            absence = 0

        return name, host, login, group, signature, version, absence

    def _send_auto_reply(self, peer: Peer) -> None:
        p = self._build(
            Command.SENDMSG,
            sender_name=self.user_name,
            sender_host=self.host_name,
            extra=self.auto_reply,
            options=int(Option.AUTORETOPT),
            peer_ip=peer.ip,
        )
        self._send_to(peer.ip, self._wire(p, peer.ip))

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------

    def find_peer(self, keyword: str) -> list[Peer]:
        """按关键词搜索对端（飞秋"搜索"功能）。"""
        with self._peers_lock:
            return [p for p in self.peers.values() if p.matches(keyword)]

    def online_peers(self) -> list[Peer]:
        with self._peers_lock:
            return list(self.peers.values())

    def log(self, text: str) -> None:
        log.info(text)
        if self.on_log:
            self.on_log(text)

    def _send_to(self, ip: str, data: bytes) -> bool:
        """向对端发送，自动使用对方上次出现过的源端口。

        找不到记录时退回本机监听端口（即标准 IPMSG 行为：双方都用 2425）。
        """
        return self.transport.send(data, ip, self.peer_port(ip))

    def peer_port(self, ip: str, fallback: Optional[int] = None) -> int:
        """取对端的端口。

        IPMSG 的文件传输要求接收方主动 connect 到**发送方**的 TCP 端口，
        所以这个值必须来自对方而非自己。双方都用默认端口时它等于 2425，
        但端口可配置，因此不能写死成自己的端口。
        """
        return self._peer_ports.get(ip) or fallback or self._port


def _default_host_name() -> str:
    """取本机主机名，失败时退回通用值。"""
    try:
        return socket.gethostname() or "unknown-host"
    except Exception:
        return "unknown-host"


def outbound_command_of(raw: bytes) -> Optional[int]:
    """从一条**出站**原始报文里取命令号；取不到返回 ``None``。

    两种封套都要认（出站抓包会给每一条报文起名，认错了就分不清
    "哪几条是群图占位、哪几条是分块"）：

    * 群通道 8 个 ``#`` 的封套 —— 交给 :func:`group_message.group_command_of`，
      它只拆封套 + 5 段头，**不解密**（我们自己的 MAC 也能解，但没必要）；
    * 普通封套 ``ver:报文号:昵称:主机:命令:附加段`` —— 命令在第 5 段。
    """
    try:
        cmd = gmsg.group_command_of(raw)
    except Exception:                   # noqa: BLE001 - 认不出就当普通报文
        cmd = None
    if cmd is not None:
        return cmd
    head = raw.split(b":", 5)
    if len(head) < 5:
        return None
    try:
        return int(head[4])
    except ValueError:
        return None


# --------------------------------------------------------------------------
# 便捷构造：协议字段合成（对外暴露，便于测试与高级用法）
# --------------------------------------------------------------------------

def make_entry_command(absence: int = 0) -> int:
    """构造 BR_ENTRY 的 32 位命令字段。"""
    options = 0
    if absence:
        options |= int(Option.ABSENCEOPT)
    return encode_command(Command.BR_ENTRY, Option(options & 0xFFFFFF00))
