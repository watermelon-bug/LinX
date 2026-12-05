"""原版飞秋的「加群邀请」（``0xC5`` / ``0xC9``，§2.90）。

## 这条结论推翻了什么

旧结论（README §2.88）是"加群邀请由**服务端**受理，局域网里发不出去"。
2026-11-06 的静态取证把它推翻了：

* ``feiq.exe`` 里**一个 URL / 域名都没有** —— 它根本不联网找服务器；
* 群资料存在**本地** ``%APPDATA%\\FeiQ\\feiq.ini`` 的 ``[FeiQQnfo]`` 里；
* 抓到的 ``C5`` 是**点对点 UDP 2425**，载荷里就写着群号、群名、群主 ``(MAC)``。

真正的机制是：**群主把群资料点对点发给被邀请者**，被邀请者（原版）弹框问
"要不要加入"，点了"是"就在**本地**建出一个群。全程没有第三方。

旧实验里五次伪造"全被丢"也解释得通了 —— 当时让 ``PC`` 当发送者去发一条
"群主是 ``haha``"的邀请，在被邀请者眼里就是**冒充群主**，被丢是必然的。

## 报文结构（两段）

::

    <密文头 head_len 字节> + <群资料明文 617 字节>

``head_len`` **就写在封套第 6 段**（``1_lbt6_0#…#<head_len>#4000#9``），
这是分流的现成判据：

===========  =========  =========================  ==========================
命令           head_len   密文头解出来                 群号偏移
===========  =========  =========================  ==========================
``0xC5``      24         ``<gid>_<seq>|#``           25
``0xC9``      32         ``QUNMSGMARK#<gid>_<seq>#``  33
``0xC6``      32         ``QUNMSGMARK#<gid>_<seq>#``  （无群资料，纯群消息）
``0xCA``      24         ``QUNMSGMARK#<gid>#``        （同上）
``0xCD``      0          —                            （附加段 = 群号 ASCII）
===========  =========  =========================  ==========================

密文头用的是**和群消息一模一样**的 Blowfish-CBC（IV 全 0、密钥 = 发送方 MAC
串、填充值 = 个数），所以直接复用 :mod:`linx.protocol.group_message` 的实现。

``C9`` 的主体和 ``C5`` **完全相同**，只是密文头长 8（多带了 ``QUNMSGMARK#``
前缀），所以群号偏移整体 +8。

## 群资料明文的字段

=======  ======  ================================================
偏移      长度    内容
=======  ======  ================================================
0        1       类型：``C5`` 里 ``0x00``，``C9`` 里 ``0x80``（实测还有个 ``0xbc``）
1        4       群号 ``uint32`` 小端（``3956353111`` = ``57 28 d1 eb``）
5        —       群名，**GBK**、``\\0`` 结尾
373      2       ``20 00`` —— 群主字段的标签
375      14      ``(1A1B1C1D1E1F)`` —— 群主 ``(MAC)``（``\0`` 收尾在 389）
441      2       ``d0 07`` —— 同一个群主，第二处的标签
443      14      ``(1A1B1C1D1E1F)`` —— 同一个群主，第二处
573      —       **成员表**：12 字节一个 MAC，ASCII、无分隔（见下）
=======  ======  ================================================

## 成员表（2026-11-06 定案）

`_ref/invite_capture/0x00C5_01.bin` 与 `0x00C9_01.bin` 是**同一个群**
（`ebd12857`「tell」、同一个发送者），逐字节 diff **只差两处**：

* ``info[0]``：``C5`` = ``0x00``，``C9`` = ``0x80``；
* ``info[573:585]``：``C9`` 里是发送者 MAC 的 12 个 ASCII 字符，
  ``C5`` 里是**未初始化堆垃圾**（``a9 19 00 f6 3e 9a 77 …``，每次不一样）。

⇒ ``573`` 起就是成员表，``C5`` 是"不带成员的简版"、``C9`` 才带。
``617 - 573 = 44``，按 12 字节一槽只放得下 **3 个**，尾部 8 字节用途未知。

★ **成员表只在 ``C9`` 里有效，而且 ``C9`` 不能单独用来建群**（见下面"两种命令
的分工"）。

## 两种命令的分工（2026-11-06 实测）

| 发什么 | 结果 |
|---|---|
| 只发 ``C5`` | **建群成功**（群视图里立刻多一行） |
| 只发 ``C9`` | **完全不理会**（哪怕 ``byte0`` 写成 ``0x80``/``0xbc``） |
| 先 ``C5`` 再 ``C9`` | 建群成功，``C9`` 用来补成员 |

合理的解释：``C9`` 是"已加入群的资料全量同步"，本地没有这个群时没有对象可更新，
于是被丢。所以要带成员，必须**先 C5 建群、再 C9 补表**。

★ 中间那一大片（约 360 字节）是**未初始化的堆内容**：里面有 ``68 a7 19 00``
这种进程地址，每次重发都不一样。所以解析时**只按上面几个锚点取值**，
不去猜结构；构造时也不能指望"把中间填 0 就行"（原版读哪个字段还没验）。
"""

from __future__ import annotations

import re
import struct
import time
from dataclasses import dataclass
from typing import Iterable, Optional

from .constants import LEGACY_ENCODING
from .group_message import decrypt_payload, encrypt_payload

#: 加群邀请主包。``2097349 = 0x2000C5``（高位的 ``0x200000`` 是 FILEATTACHOPT）。
CMD_INVITE = 0x2000C5

#: 同一束里的"全量"版本，主体与 ``C5`` 相同、密文头多 8 字节。
CMD_INVITE_FULL = 0x2000C9

#: 只取低 8 位比较用（命令号可能带选项位）。
INVITE_BASE = 0xC5
INVITE_FULL_BASE = 0xC9

#: 群成员身份上报（§2.90 ⑪）。**没有高位选项位**，就是裸的 198。
#: 和 C5/C9 挤在同一套私有封套里，封套第 6 段写 32（密文头长度）。
PRESENCE_CMD = 0xC6
PRESENCE_BASE = 0xC6

#: ``C5`` 的密文头长度。
HEAD_SHORT = 24

#: 封套第 2 段那个 ``flag`` 的默认值。
#:
#: ⚠ **两个原版给的答案不一样**，所以它被做成参数（``build_invite_datagram(flag=)``）：
#:
#: * 虚机原版（2013 正式版 3.0.0.1，`172.31.58.26`）发的是 ``524416``（``0x80080``），
#:   `C5`/`C6`/`C9`/`CA`/`CD` 六条样本全是它；
#: * 本机原版（同一个版本号，`192.168.134.1`）发的是 ``128``（``0x80``），
#:   和组播群消息一样。
#:
#: ⇒ 它**不是版本差异**，更像是按网卡/运行环境变的（``0x80000`` 这一位可能表示
#: "走多播"）。到底哪个才决定"受理"，2026-11-06 还没做干净对照，
#: 所以默认取 ``128``（本机原版实测就是这个）。
INVITE_FLAG = 128

#: 虚机样本里那个值，留着做对照实验。
INVITE_FLAG_ALT = 524416

#: ``C9`` 的密文头长度。
HEAD_LONG = 32

#: 群资料明文的固定长度（``C5`` 641 - 24 = ``C9`` 649 - 32）。
INFO_LEN = 617

#: 成员表在群资料里的起点。**逐字节 diff `0x00C5_01` / `0x00C9_01` 定出来的**
#: （同一个群、同一个发送者，除 ``byte0`` 外只有这里不同）。
MEMBER_OFF = 573

#: 成员表里一项的长度：12 个 ASCII 十六进制字符，**没有分隔符**。
MEMBER_STRIDE = 12

#: 最多放得下几个成员：``(617 - 573) // 12 = 3``。尾部还剩 8 字节，用途不明。
MEMBER_MAX = (INFO_LEN - MEMBER_OFF) // MEMBER_STRIDE

#: 密文头解密后必须匹配这个形状才认。
#:
#: ``C5`` 是 ``<gid>_<seq>|#``（注意是竖线，不是 ``QUNMSGMARK#`` 前缀），
#: ``C9`` 是 ``QUNMSGMARK#<gid>_<seq>#``。两种都收，统一在这里匹配。
_HEAD_RE = re.compile(rb"^(?:QUNMSGMARK#)?([0-9a-fA-F]{8})_(\d+)[|#]")

#: 群主在群资料里的写法：``(12 位十六进制)``。
_OWNER_RE = re.compile(rb"\(([0-9A-Fa-f]{12})\)")


@dataclass
class GroupInvite:
    """一条已解析的加群邀请。"""

    wire_gid: str = ""        # 8 位十六进制群标识（和群消息里的同一个）
    number: str = ""          # 十进制群号（界面上那个"群号码"）
    name: str = ""            # 群名称，GBK 解出来的
    owner_mac: str = ""       # 群主 MAC，12 位
    seq: int = 0              # 这条邀请自己的序号
    is_full: bool = False     # 来自 C9 还是 C5
    members: tuple[str, ...] = ()   # 成员表里的 MAC（只有 C9 有）

    @property
    def owner_display(self) -> str:
        """群主的显示形式 —— 原版写的就是带括号的 ``(MAC)``。"""
        return f"({self.owner_mac})" if self.owner_mac else ""


def _looks_like_head(plain: bytes) -> Optional[tuple[str, int]]:
    """密文头解出来后判断"这是不是邀请头"，是就返回 ``(gid, seq)``。"""
    if not plain:
        return None
    m = _HEAD_RE.match(plain)
    if not m:
        return None
    return m.group(1).decode("ascii"), int(m.group(2))


def parse_invite(
    payload: bytes, key: bytes, head_len: Optional[int] = None
) -> Optional[GroupInvite]:
    """解析一条 ``C5`` / ``C9`` 的**载荷**。

    :param payload: 第 5 个冒号之后的全部字节（**未解密**）。
    :param key: 发送方 MAC 串的字节形式 —— 它就是 Blowfish 密钥，从报文
        Ver 段第 3 子段取（和群消息同一套规则，见模块文档）。
    :param head_len: 密文头长度；不给就按 24 / 32 依次试。
    :return: 解析成功返回 :class:`GroupInvite`，否则 ``None``。

    ★ 返回 ``None`` 是**常态**：网段里别人的群、别的版本、以及任何解不开的
    私有报文都会走到这里。调用方不要把它当异常。

    ★ 三重校验，缺一不可（密钥错时 Blowfish 吐的是随机字节，单看"解出来像
    文本"会误判）：

    1. 解出来的头必须匹配 ``<gid>_<seq>[|#]``；
    2. 头里的 ``gid`` 必须等于群资料里那个 ``uint32`` 群号的十六进制写法
       （``3956353111 == 0xEBD12857``）；
    3. 群名必须是能按 GBK 解出来的、不含控制字符的串。
    """
    if not key:
        return None
    lengths = (head_len,) if head_len else (HEAD_SHORT, HEAD_LONG)
    for hl in lengths:
        if hl <= 0 or len(payload) <= hl + 5:
            continue
        head = _looks_like_head(decrypt_payload(key, payload[:hl]))
        if head is None:
            continue
        gid, seq = head

        # 群资料明文：0x00 标记 + uint32 群号 + 群名
        info = payload[hl:]
        number = struct.unpack("<I", info[1:5])[0]
        if "%08x" % number != gid.lower():
            # 头和资料对不上 —— 密钥对但结构不对，或根本不是邀请
            continue

        end = info.find(b"\x00", 5)
        if end < 0:
            end = len(info)
        raw_name = info[5:end]
        try:
            name = raw_name.decode(LEGACY_ENCODING)
        except UnicodeDecodeError:
            continue
        if any(ord(ch) < 32 for ch in name):
            continue

        owner = ""
        m = _OWNER_RE.search(info)
        if m:
            owner = m.group(1).decode("ascii")

        return GroupInvite(
            wire_gid=gid.lower(),
            number=str(number),
            name=name,
            owner_mac=owner.upper(),
            seq=seq,
            is_full=(hl == HEAD_LONG),
            members=read_members(info),
        )
    return None


def read_members(info: bytes) -> tuple[str, ...]:
    """从群资料里取成员表（只在 ``C9`` 里有意义，``C5`` 那块是堆垃圾）。

    ★ ``C5`` 的这块**必须不看** —— 真实样本里它是未初始化堆内容，
    照读会把 ``68 a7 19 00`` 这种字节当成成员 MAC。
    """
    out: list[str] = []
    for i in range(MEMBER_MAX):
        slot = MEMBER_OFF + i * MEMBER_STRIDE
        chunk = info[slot:slot + MEMBER_STRIDE]
        if len(chunk) < MEMBER_STRIDE:
            break
        try:
            text = chunk.decode("ascii")
        except UnicodeDecodeError:
            continue
        if text.strip("\x00") and all(ch in "0123456789ABCDEF" for ch in text):
            out.append(text)
    return tuple(out)



def build_invite(
    key: bytes,
    wire_gid: str,
    seq: int,
    name: str,
    owner_mac: str,
    *,
    full: bool = False,
    template: Optional[bytes] = None,
    members: Iterable[str] = (),
) -> bytes:
    """拼一条加群邀请的**载荷**（已加密）。

    :param key: 发送方 MAC 串的字节形式（= 加密密钥）。
    :param wire_gid: 8 位十六进制群标识。
    :param seq: 序号。
    :param name: 群名（GBK）。
    :param owner_mac: 群主 MAC，12 位。
    :param full: ``True`` 出 ``C9`` 形状（密文头 32），``False`` 出 ``C5``（24）。
    :param template: **强烈建议给**。群资料那 617 字节里约 360 字节是原版的
        未初始化堆内容，哪些字段会被读还没验完；给了模板就做等长替换，
        只动群号 / 群名 / 群主这三处锚点，其余逐字节保留。

    :return: 完整载荷。**注意**：调用方要自己按 ``head_len`` 往封套第 6 段里写
        长度（``C5`` 写 24、``C9`` 写 32），否则对端分不出这是邀请。
    """
    hl = HEAD_LONG if full else HEAD_SHORT
    number = int(wire_gid, 16)

    if full:
        head_plain = b"QUNMSGMARK#%s_%d#" % (wire_gid.encode("ascii"), int(seq))
    else:
        head_plain = b"%s_%d|#" % (wire_gid.encode("ascii"), int(seq))
    # ★ 密文头必须**定长**：原版 C5 恒为 24 字节、C9 恒为 32，而 Blowfish 的
    #   填充值最多只能表达 8 个字节。所以短了要**补 NUL**（C 字符串，对端按
    #   strlen 读，尾部补什么都行），绝不能把 seq 截断 —— 截断会破坏它的
    #   单调性，而 seq 落后于群水位的消息会被原版静默丢弃（§2.89 ⑮）。
    #   留 1 个字节给填充，`linx_pad` 才会补出 hl；一个字节都不留时它会多进一块。
    plain = head_plain + b"\x00"
    if len(plain) < hl:
        plain = plain.ljust(hl - 1, b"\x00")
    head = encrypt_payload(key, plain)
    if len(head) != hl:          # 头长跑偏就是不变量破了，宁可炸也别发出去
        raise ValueError(
            "邀请密文头长度 %d != %d（gid=%r seq=%r）"
            % (len(head), hl, wire_gid, seq)
        )

    if template is not None:
        info = bytearray(_template_info(template))
        info[1:5] = struct.pack("<I", number)
        old_end = info.find(b"\x00", 5)
        if old_end < 0:
            old_end = len(info)
        width = old_end - 5
        info[5:old_end] = name.encode(LEGACY_ENCODING)[:width].ljust(width, b"\x00")
        # 群主在群资料里出现**两次**（``20 00`` 和 ``d0 07`` 之后各一处），
        # 两处都要改 —— 只改一处时解析回来仍会读到旧值（实测踩过）。
        patched = _OWNER_RE.sub(b"(" + owner_mac.upper().encode()[:12] + b")", bytes(info))
        info = bytearray(patched)
        # 模板是 C5 时成员表那块是堆垃圾，必须**先清干净再填**，
        # 否则对端会把垃圾当成员 MAC 读进去。
        info[MEMBER_OFF:] = b"\x00" * (INFO_LEN - MEMBER_OFF)
    else:
        info = bytearray(_blank_info(number, name, owner_mac, full=full))

    if full:
        info[0] = 0x80
        for i, mac in enumerate(list(members)[:MEMBER_MAX]):
            slot = MEMBER_OFF + i * MEMBER_STRIDE
            info[slot:slot + MEMBER_STRIDE] = _mac12(mac)

    return head + bytes(info)



def _template_info(template: bytes) -> bytes:
    """从一条真实报文里切出 617 字节的"群资料明文"部分。

    模板可能是完整报文（``1_lbt6_0#…:cmd:载荷``），也可能只是载荷。
    """
    if template.startswith(b"1_lbt6_0#"):
        body = template.split(b":", 5)[-1]
    else:
        body = template
    for hl in (HEAD_SHORT, HEAD_LONG):
        if len(body) >= hl + INFO_LEN:
            return body[hl:hl + INFO_LEN]
    return body[-(INFO_LEN):]


def _blank_info(
    number: int,
    name: str,
    owner_mac: str,
    *,
    full: bool = False,
    members: Iterable[str] = (),
) -> bytes:
    """没有模板时凑一份"干净"的群资料。

    ⚠ ``C5`` 这条形状**已被原版受理**（2026-11-06 实测建群成功），但
    ``C9`` 的成员表只是按 diff 定出的位置，**还没在界面里看到成员**。

    锚点位置照真实样本摆：群主在 ``+373`` 和 ``+441``（前置分别是 ``20 00`` /
    ``d0 07``），成员表从 ``+573`` 起。

    群名最长只能占 ``373 - 5 - 2 = 366`` 字节，超了会盖住群主那两处锚点，
    所以显式截断并留 2 字节余量。
    """
    info = bytearray(INFO_LEN)
    info[0] = 0x80 if full else 0x00          # C9 才带成员表，标记位不同
    info[1:5] = struct.pack("<I", number)
    name_bytes = name.encode(LEGACY_ENCODING)[:360]
    info[5:5 + len(name_bytes)] = name_bytes

    owner = b"(%s)" % owner_mac.upper().encode()[:12]
    info[373:375] = b"\x20\x00"
    info[375:375 + len(owner)] = owner
    info[441:443] = b"\xd0\x07"
    info[443:443 + len(owner)] = owner

    for i, mac in enumerate(list(members)[:MEMBER_MAX]):
        slot = MEMBER_OFF + i * MEMBER_STRIDE
        info[slot:slot + MEMBER_STRIDE] = _mac12(mac)
    return bytes(info)


def _mac12(mac: str) -> bytes:
    """把一个 MAC 规整成成员表要的 12 个大写十六进制字符（ASCII 字节）。"""
    text = "".join(ch for ch in (mac or "").upper() if ch in "0123456789ABCDEF")
    return text[:MEMBER_STRIDE].ljust(MEMBER_STRIDE, "0").encode("ascii")



# ---------------------------------------------------------------- 整包

def build_invite_datagram(
    nick: str,
    host: str,
    sender_mac: str,
    wire_gid: str,
    seq: int,
    name: str,
    owner_mac: str,
    *,
    packet_no: int = 0,
    full: bool = False,
    template: Optional[bytes] = None,
    flag: Optional[int] = None,
    members: Iterable[str] = (),
) -> bytes:
    """构造一条可以直接发出去的加群邀请数据报（``0xC5`` / ``0xC9``）。

    ★ 封套和群消息**完全同一套**（``1_lbt6_0#…#<密文头长>#4000#9``），
    区别只有两处：

    * 第 6 段填的是**密文头长度**（``C5`` = 24、``C9`` = 32），不是密文总长；
    * 命令号写 ``2097349``（``0x2000C5``）/ ``2097353``（``0x2000C9``）。

    接收方就是靠"第 6 段 > 0 + 命令号"把它从普通报文里分出来的，填错一处
    对端就当普通报文或未知命令丢掉。

    :param sender_mac: 发送方 MAC —— 同时是加密密钥；**发给原版时它必须等于
        ``owner_mac``**，否则在被邀请者眼里是"别人冒充群主在邀请我"（§2.90）。
    :param flag: 封套第 2 段，见 :data:`INVITE_FLAG`。两个原版给的值不一样，
        留空用默认（128）。
    """
    payload = build_invite(
        sender_mac.encode("ascii"),
        wire_gid,
        seq,
        name,
        owner_mac,
        full=full,
        template=template,
        members=members,
    )
    head_len = HEAD_LONG if full else HEAD_SHORT
    ver = "1_lbt6_0#%d#%s#0#0#%d#4000#9" % (
        INVITE_FLAG if flag is None else int(flag), sender_mac, head_len,
    )
    command = CMD_INVITE if not full else CMD_INVITE_FULL
    if packet_no <= 0:
        packet_no = (int(time.time() * 1000) & 0x7FFFFFFF) or 1
    head = "%s:%d:%s:%s:%d:" % (
        ver, packet_no, _clean(nick), _clean(host), command,
    )
    return head.encode(LEGACY_ENCODING, "replace") + payload


def build_presence_datagram(
    nick: str,
    host: str,
    sender_mac: str,
    wire_gid: str,
    seq: int,
    *,
    packet_no: int = 0,
    flag: Optional[int] = None,
) -> bytes:
    """构造一条 ``0xC6``（198）**群成员身份上报**数据报（§2.90 ⑪）。

    ★ 这是"建群看不到其他人"的最终答案。2026-11-06 双原版抓包定案：

    * ``C9``（2097353）只广播**群资料**（617 字节），对方不会因此把你记进
      成员表 —— 试过 flag / seq / ``info[0]`` / 模板 / 组播 / 连发 10 条，
      群窗口一律 ``成员列表(1/1)``；
    * ``C6``（198）载荷只有 **32 字节密文头 + 一个未加密的 ``'0'``**，明文
      ``QUNMSGMARK#<gid>_<seq>#``，语义是"**我在群 X 里**"。补发 3 条 C6，
      对方成员列表立刻多出一行（2/2）。

    密文头和 ``C9`` 完全同一套（Blowfish-CBC、IV 全 0、密钥 = 发送方 MAC），
    所以这里直接复用 :func:`build_invite` 的前 32 字节，丢掉后面的群资料。

    :param sender_mac: **必须是真网卡 MAC**（``primary_mac()``），不是群身份串 ——
        群身份首字节置了本地管理位，原版好友列表里对不上（§2.90 ⑦）。
    """
    wire_gid = (wire_gid or "").strip().lower()
    if len(wire_gid) != 8:
        raise ValueError("群标识必须是 8 位十六进制，得到 %r" % wire_gid)
    #: C6 头部定长 32，装下 ``QUNMSGMARK#`` 后 seq 最多 9 位（§2.90 ⑤）
    useq = int(seq) % 1000000000
    payload = build_invite(
        sender_mac.encode("ascii"), wire_gid, useq, "", sender_mac,
        full=True,
    )[:HEAD_LONG]
    ver = "1_lbt6_0#%d#%s#0#0#%d#4000#9" % (
        INVITE_FLAG if flag is None else int(flag), sender_mac, HEAD_LONG,
    )
    if packet_no <= 0:
        packet_no = (int(time.time() * 1000) & 0x7FFFFFFF) or 1
    head = "%s:%d:%s:%s:%d:" % (
        ver, packet_no, _clean(nick), _clean(host), PRESENCE_CMD,
    )
    return head.encode(LEGACY_ENCODING, "replace") + payload + b"0"


def parse_presence(payload: bytes, key: bytes) -> Optional[tuple[str, int]]:
    """解析 ``0xC6`` 的密文头，成功返回 ``(wire_gid, seq)``。

    ``payload`` 是经典头第 5 个冒号之后的全部字节（32 字节密文 + ``'0'``）。
    密钥 = 报文 Ver 段第 3 子段的发送方 MAC。
    """
    if not key or len(payload) < HEAD_LONG:
        return None
    head = _looks_like_head(decrypt_payload(key, payload[:HEAD_LONG]))
    if head is None:
        return None
    gid, seq = head
    return gid.lower(), seq


def _clean(value: str) -> str:
    """昵称/主机名里不能有冒号或井号，否则整包字段错位。"""
    return (value or "").replace(":", "").replace("#", "").replace("\x00", "")
