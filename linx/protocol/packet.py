"""IPMSG / 飞秋 报文编解码。

报文格式（官方规范 Draft-9，[SPEC]）：

    Ver : PacketNo : SenderName : SenderHost : CommandNo : AdditionalSection

  - ``Ver``        协议版本，固定 ``1``
  - ``PacketNo``   报文序号（十进制，需唯一，通常取时间戳或自增计数）
  - ``SenderName`` 发送者用户名
  - ``SenderHost`` 发送者主机名
  - ``CommandNo``  32 位命令字段（低 8 位命令 + 高 24 位选项），十进制
  - ``AdditionalSection``  命令相关附加数据

分隔细节（这些细节决定了能否和飞秋/飞鸽互通）：
  - 前 5 段用 ``:`` 分隔，冒号是**硬分隔符**；
    因此用户名/主机名中的 ``:`` 必须被替换（飞秋替换为空格）。
  - 第 5 个 ``:`` 之后的所有内容整体属于附加段，其中可以自由包含 ``:``。
  - 附加段内部再用 ``\\0`` 分隔"消息正文 / 附件列表 / 扩展信息"。
"""

from __future__ import annotations

import time
import threading
from dataclasses import dataclass, field
from typing import Optional

from .constants import (
    Command,
    DEFAULT_ENCODING,
    LEGACY_ENCODING,
    MAX_PACKET_BYTES,
    PROTOCOL_VERSION,
    UTF8_OPTIONS,
    command_name,
    decode_command,
)

# --------------------------------------------------------------------------
# 报文序号生成器：保证同一进程内单调递增且全局唯一
# --------------------------------------------------------------------------

_packet_lock = threading.Lock()
_last_packet_no = 0


def next_packet_no() -> int:
    """生成下一个报文序号。

    规范允许任意不重复的十进制数，多数实现直接用 ``time()``。
    但在同一秒内连续发送多条消息时 ``time()`` 会撞号，导致对方的
    回执（RECVMSG）无法唯一对应，因此这里使用"时间戳 + 单调递增修正"。
    """
    global _last_packet_no
    with _packet_lock:
        now = int(time.time())
        if now <= _last_packet_no:
            _last_packet_no += 1
        else:
            _last_packet_no = now
        return _last_packet_no


def _sanitize_field(value: str) -> str:
    """把字段中的分隔符 ``:`` 替换掉，避免破坏报文结构。

    ⚠️ 这里**替换成空格是本项目的选择，不是生态约定**。

    早期注释写过"飞秋与飞鸽的实际做法是把冒号替换为空格"—— 这句话没有证据，
    已被推翻。一个与飞秋实测互通的第三方实现（``compilelife/feiq``）用的是
    **``\\x08`` 转义**：``feiqlib/feiqcommu.cpp`` 里
    ``setMyName()`` 执行 ``std::replace(mName.begin(), mName.end(),
    HLIST_ENTRY_SEPARATOR, (char)HOSTLIST_DUMMY)``，即 ``:`` → ``\\x08``；
    解析侧 ``dumpRaw()`` 再做反向 ``\\x08`` → ``:``。
    而 ``HOSTLIST_DUMMY = 0x08`` 本身就是 IPMSG ``ipmsg.h`` 里的既有常量。

    那么为什么不跟着改成 ``\\x08``？因为**替换成什么**在两种解读下并不都安全：
    若对端确实按 ``\\x08`` 转义，我们用空格就只是名字显示不带冒号（可接受的失真）；
    若对端并不转义，我们改成 ``\\x08`` 反而会往对方界面上塞一个控制字符。
    既然现在没有实测证据能判定飞秋属于哪一种，就保留失真最小的做法（空格）。
    判定实验很简单：把一个名字里**带冒号**的昵称配置给飞秋端，看它发出来的
    第 3 段里那个冒号位置是 ``\\x08`` 还是被删掉了 —— 见到 ``\\x08`` 就可以
    把收发两侧一起切过去（注意必须同时改 ``from_bytes`` 的反向还原）。
    """
    return (value or "").replace(":", " ")


@dataclass
class Packet:
    """一条 IPMSG 报文。"""

    packet_no: int
    command: int
    sender_name: str = ""
    sender_host: str = ""
    extra: str = ""

    #: Ver 段。规范要求固定 ``"1"``，但飞秋把它当能力信标用，
    #: 需要保真时传入 :func:`~linx.protocol.constants.feiq_version_string`。
    version: str = PROTOCOL_VERSION

    #: 记录原始字节，便于取证与排错
    raw: bytes = field(default=b"", repr=False)

    # ---- 便捷视图 ----

    @property
    def command_id(self) -> int:
        """低 8 位命令号"""
        return decode_command(self.command)[0]

    @property
    def option_flags(self) -> int:
        """高 24 位选项位"""
        return decode_command(self.command)[1]

    @property
    def command_label(self) -> str:
        """可读命令名（用于日志）"""
        return command_name(self.command)

    # ---- 附加段拆分 ----

    def extra_segments(self) -> list[str]:
        """按 ``\\0`` 拆分附加段。

        飞秋的约定（[OBS]，需运行时复核）：
            segments[0] = 消息正文
            segments[1] = 附件列表（含 FILEATTACHOPT 时存在）
            segments[2] = 扩展信息（个性签名 / 版本 / MAC 等）
        """
        return self.extra.split("\x00") if self.extra else [""]

    @property
    def message_text(self) -> str:
        """取附加段中的消息正文。"""
        segs = self.extra_segments()
        return segs[0] if segs else ""

    @property
    def extra_scalar(self) -> str:
        """把附加段当**单个标量**取出来，并去掉所有 NUL。

        用于那些"附加段只放一个值"的命令：``RECVMSG``/``READMSG`` 的报文号、
        ``SENDINFO`` 的版本串等。

        为什么不能直接用 ``extra.strip()``：``str.strip()`` 只去空白，
        **不去 NUL**。而飞秋会在这些字段后面补一个 ``\\x00`` ——
        实测它回的 RECVMSG 附加段是 ``b'1791725057\\x00'``，直接
        ``int()`` 会抛 ValueError，回执就被静默丢掉了。
        """
        return self.message_text.replace("\x00", "").strip()

    # ---- 编码 ----

    @property
    def uses_utf8(self) -> bool:
        """对端是否声明本条报文是 UTF-8 编码。"""
        return bool(self.command & UTF8_OPTIONS)

    def to_bytes(self, encoding: str = LEGACY_ENCODING) -> bytes:
        """序列化为可发送的字节串。

        :param encoding: **必须**与调用方给对端选择的编码一致。
            默认使用 :data:`~linx.protocol.constants.LEGACY_ENCODING`，
            因为这是能覆盖飞秋/飞鸽的最大公约数。

        ⚠️ **命令字段后面永远要跟一个 ``:``，哪怕附加段是空的。**

        这不是可有可无的格式细节，而是"空附加段报文能不能被收到"的分水岭。
        飞秋的报文解析器是**按分隔符数**判合法的：它要连续切出 5 个字段
        （Ver / PktNo / Name / Host / Command），"连续切出 5 个"意味着
        报文里**必须出现至少 5 个冒号**。切不满就直接把整个数据报丢掉。

        于是 ``1:1699:alice:PC:209``（4 个冒号）会被**整包丢弃**，
        而 ``1:1699:alice:PC:209:``（5 个冒号）才会被当作
        "带空附加段的合法报文"处理。

        这条对照证据来自一个与飞秋**实测互通**的第三方实现
        （``compilelife/feiq`` 的 ``feiqlib/feiqcommu.cpp``）：

        * 封包侧 ``pack()``：``os<<mVersion<<sep<<packetNo<<sep<<mName
          <<sep<<mHost<<sep<<cmdId<<sep;`` —— 拼接时命令后无条件补一个 ``sep``，
          之后才追加内容（窗口抖动的内容是空串，等于什么都不写）。
        * 解析侧 ``dumpRaw()``：``while (count < value.size())`` 里
          ``std::find(ptr, last, ':')`` 找不到分隔符就 ``break``，
          循环后 ``if (count < value.size()) return false;`` —— 整包判废。

        受影响的正是**所有"不带附加段"的私有命令**：窗口抖动（0xD1）、
        正在输入 / 结束输入（0x79 / 0x7A）。它们此前一直被静默丢弃，
        表现就是"对端毫无反应"—— 而命令号其实是对的。

        （参考实现还会在末尾 ``os.put(0)`` 补一个 NUL。实测不补也能被
        飞秋正常接收——我们此前的 SENDMSG/回执一直是通的——所以这里
        **刻意不补**，以免改变附加段的切分语义。）
        """
        head = ":".join(
            (
                self.version or PROTOCOL_VERSION,
                str(self.packet_no),
                _sanitize_field(self.sender_name),
                _sanitize_field(self.sender_host),
                str(self.command),
            )
        )
        text = f"{head}:{self.extra}"
        data = text.encode(encoding, errors="replace")
        if len(data) > MAX_PACKET_BYTES:
            raise ValueError(
                f"报文长度 {len(data)} 超过上限 {MAX_PACKET_BYTES}，"
                "请改用文件传输通道或拆分消息"
            )
        return data

    @classmethod
    def from_bytes(
        cls, data: bytes, encoding: Optional[str] = None
    ) -> Optional["Packet"]:
        """从字节串解析报文。

        解析策略（保证健壮性）：
          1. ``encoding=None``（推荐）时**先嗅探**：把报文头按 ASCII 切出命令
             字段，看它有没有带 UTF-8 能力位，据此决定用 UTF-8 还是 GBK。
             这是唯一可靠的做法 —— 编解码必须跟着发送方的声明走，
             猜测（先试 UTF-8 再退 GBK）会让飞秋的 GBK 正文被误读成 UTF-8。
          2. 只对**前 5 个冒号**做切分，第 6 段起全部视为附加段，
             这样恰好满足"附加段内可含冒号"的规范要求。
        """
        if not data:
            return None

        if encoding is None:
            encoding = sniff_encoding(data)

        text = _decode_best_effort(data, encoding)

        parts = text.split(":", 5)
        if len(parts) < 5:
            return None

        try:
            packet_no = int(parts[1])
            command = int(parts[4])
        except ValueError:
            return None

        extra = parts[5] if len(parts) > 5 else ""
        return cls(
            packet_no=packet_no,
            command=command,
            sender_name=parts[2],
            sender_host=parts[3],
            extra=extra,
            version=parts[0],
            raw=data,
        )

    def __str__(self) -> str:  # pragma: no cover - 仅用于调试输出
        return (
            f"<Packet #{self.packet_no} {self.command_label} "
            f"from={self.sender_name}@{self.sender_host} "
            f"extra={self.extra[:60]!r}>"
        )

    @property
    def raw_extra(self) -> bytes:
        """附加段的**原始字节**（不经过任何解码）。

        为什么需要：:attr:`extra` 是按对端声明的编码**解码**出来的，``errors``
        兜底会把非法的字节换成 U+FFFD，信息就没了。而飞秋的共享密码在线上是
        逐字节 ``^0x7F`` 加扰的（§2.86 ⑲），加扰后常常不是合法 GBK，
        再想还原就只能拿原始字节算 —— 从 :attr:`raw` 里按"前 5 个冒号"
        重新切一次，与 :meth:`from_bytes` 的切法保持一致。
        """
        if not self.raw:
            return b""
        parts = bytes(self.raw).split(b":", 5)
        return parts[5] if len(parts) > 5 else b""


def sniff_encoding(data: bytes) -> str:
    """只看报文头，判断这条报文是 UTF-8 还是 GBK。

    命令字段（第 5 段）是纯 ASCII 十进制数，因此可以在**不解码正文**的前提下
    先把它取出来 —— 这也正是它能当编码指针用的原因：

    - 带 ``UTF8OPT``/``CAPUTF8OPT`` -> UTF-8（我们自己和飞鸽的 UTF-8 模式）；
    - 不带 -> GBK（原版飞秋、老版飞鸽传书）。

    取不到命令字段时按 GBK 处理：这是国内局域网客户端的绝对主流，
    而且纯 ASCII 报文在两种编码下结果完全相同，不会误伤。
    """
    head = data.split(b":", 5)
    if len(head) < 5:
        return LEGACY_ENCODING
    try:
        command = int(head[4])
    except ValueError:
        return LEGACY_ENCODING
    return DEFAULT_ENCODING if command & UTF8_OPTIONS else LEGACY_ENCODING


def _decode_best_effort(data: bytes, encoding: str) -> str:
    """按指定编码解码，失败时有序回退。

    首选编码来自 :func:`sniff_encoding`（即发送方的声明），**不做猜测**。
    只有当它真的解不出东西（出现 U+FFFD 替换字符）才依次回退到
    另一种中文编码和 latin-1，保证任何字节流都能变成字符串而不抛异常。

    为什么不能"先试 UTF-8 再试 GBK"：反过来的方向是**静默**错的 ——
    飞秋的 GBK 中文（如 ``·ÉÇï``）往往能被 UTF-8 解码器接受并吐出一堆
    看似正常实则乱码的字符，程序无从察觉。编码必须跟着声明走。
    """
    others = [
        enc
        for enc in (DEFAULT_ENCODING, LEGACY_ENCODING, "latin-1")
        if enc != encoding
    ]
    for enc in (encoding, *others):
        try:
            text = data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
        # U+FFFD 表示解码时出现了非法字节，说明这个编码不对
        if "\ufffd" not in text:
            return text
    # 全部失败时用替换字符兜底，至少保证流程不中断
    return data.decode(encoding, errors="replace")


# --------------------------------------------------------------------------
# 报文构造快捷函数
# --------------------------------------------------------------------------

def build(
    command: Command,
    *,
    sender_name: str,
    sender_host: str,
    extra: str = "",
    options: int = 0,
    packet_no: Optional[int] = None,
    version: Optional[str] = None,
) -> Packet:
    """构造一条报文。

    :param options: 选项位（已左移好的 24 位值），会与命令号按位或合并
    :param version: Ver 段。``None`` 表示用规范值 ``"1"``；
        需要与飞秋保真互通时传
        :func:`~linx.protocol.constants.feiq_version_string` 的结果。
    """
    return Packet(
        packet_no=packet_no if packet_no is not None else next_packet_no(),
        command=(command.base | (options & 0xFFFFFF00)),
        sender_name=sender_name,
        sender_host=sender_host,
        extra=extra,
        version=version or PROTOCOL_VERSION,
    )
