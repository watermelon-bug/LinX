# -*- coding: utf-8 -*-
"""原版飞秋的**群消息**协议（UDP 组播 ``226.81.9.8:2425``）。

## 报文形状（25 条真实样本 + 双向互通实测，README §2.89）

::

    1_lbt6_0#128#A1B2C3D4E5F6#0#0#168#4000#9:1793914986:PC:PC-DEV:4194339:<密文>

    ┌── Ver 段（飞秋私有封套）───────────────────────────────┐
    │ 1_lbt6_0  固定前缀                                     │
    │ 128       标志位                                       │
    │ A1B2C3D4E5F6  **发送方 MAC 串 = 本条的 Blowfish 密钥**  │
    │ 0, 0      恒为 0                                       │
    │ 168       **密文字节数**（普通消息这里是 0！）          │
    │ 4000      配置版本                                     │
    │ 9         Ver 段尾标（IPMSG 的 Ver 字段）              │
    └────────────────────────────────────────────────────────┘
    之后才是经典 5 段头：``9:报文号:昵称:主机名:命令号:``
    最后一段是二进制密文 —— **不能按字符串解**（含 ``#``/``:``/``\\x00``）。

## 三种载荷形态（都是同一把密钥、同一种加密）

=============================  ==========================================
明文（GBK，除标记外）           含义
=============================  ==========================================
``QUNMSGMARK#<gid>_<seq>#<正文>``      群文本消息（``0x400023``）
``QUNMSGMARK#<gid>_<seq>#``            心跳 / 空正文（``0x2000C9``、``0x00C6``）
``QUNMSGMARK#<gid>#<hex8>#<hex8>#``    键交换（``0x00CA``）
=============================  ==========================================

正文之后还挂着两个东西，必须原样带上：

1. 一段**字体标记**（58 字节），原版默认是
   ``{/font;-16 0 0 0 400 0 0 0 134 0 0 2 32 微软雅黑 8404992;}``
2. 一个 ``\\x00`` 结尾，然后才是 Blowfish 填充

## 三条硬约束（都是实测出来的，改代码前先看）

* **``gid`` 必须与被加入的群一致**。用 ``deadbeef`` 冒充会被原版**直接丢弃**
  （2026-11 实测：换 gid 那次一条都没显示，其余全显示）。
* **``seq`` 必须不落后于该群的"水位"**（水位 = 群里已经用过的序号，
  **全群一份、与发送方无关**）。落后就**静默丢弃** —— 界面无提示、无回执，
  极难发现。同值重复也会被丢（同一条消息发两遍只显示一遍）。
  水位不会自己清零（静默 45 秒、连发 85 秒都没见它归零）。
  原版自己的 ``seq`` 是**开机毫秒 + 1..100 随机**（``GetTickCount``，反汇编
  ``FUN_00912D90`` 里实测，值落在 140 万~600 万），照这个量级发最稳。
  ⇒ 取号见 :meth:`linx.core.engine.LinxEngine._next_group_seq`。
  （2026-11-05 控制变量实验，工具 ``tools/_grp_seq_probe.py``，README §2.89 ⑮。）
* **发送方不能用自己的 MAC 串**。原版会把"发送者 MAC == 自己 MAC"的群消息当
  自己的回声丢掉 —— 同机联调时这会让"我发的对方看不见"，很容易误判成协议错。
  但**不要求 MAC 是真网卡**：12 位十六进制随便编都能收；原版也**不校验
  发送者是不是群成员**（用凭空编的 MAC/昵称/主机名，第一条消息照样显示）。

## 水位这条规则的边界与出处

上面那条，是十二组、八十多条控制变量报文里唯一能同时解释
"A 组同值 1/4 通过"和"E 组换 4 个身份同 seq 也只过 1 条"的规则。
但**它的记账方式没有完全还原**：`seq=0..7` 是 `0~4 丢 / 5~7 收`，
`500万→100→101` 是 `收/丢/收`，`9亿→(4 秒)→700万` 又是 `收/收`。
最可能是水位会被原版的周期广播（单播 `0xCC`，载荷 `<%08x>|<seq>#`，
内容就是"群内 0x23 的最后序号"）刷写，所以既会被顶高也会掉回来。
实践上只要**量级对、且不低于群里的最新值**就不会踩坑，别去猜实现细节。

## 密钥从哪来

就在 Ver 段第 3 个字段里，**明文**。所以接收端不需要任何预共享密钥，按报文里
那个 MAC 串去解就行 —— 这也是为什么同一台机器换个 MAC 就换了身份。
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

from .blowfish import Blowfish, linx_pad, linx_unpad, BLOCK_SIZE
from .constants import LEGACY_ENCODING
from .packet import next_packet_no as _classic_packet_no  # noqa: E402

__all__ = [
    "CMD_GROUP_TEXT",
    "CMD_GROUP_HEARTBEAT",
    "CMD_GROUP_EMPTY",
    "CMD_GROUP_KEYX",
    "CMD_GROUP_LEAVE",
    "parse_leave_text",
    "GROUP_MARK",
    "DEFAULT_FONT_MARK",
    "GROUP_MULTICAST_ADDR",
    "GROUP_PAYLOAD_CLOCK",
    "GroupMessage",
    "build_plaintext",
    "parse_plaintext",
    "encrypt_payload",
    "decrypt_payload",
    "build_datagram",
    "parse_datagram",
    "group_command_of",
    "parse_share_plaintext",
    "CMD_GROUP_SHARE_REQ",
    "CMD_GROUP_SHARE_ANSWER",
    "CMD_GROUP_SHARE_DOWNLOAD",
    "CMD_GROUP_SHARE_LIST",
    "CMD_GROUP_INFO_ANSWER",
    "SHARE_ANSWER_SEP",
    "DOWNLOAD_KEY_SEP",
    "parse_download_request",
    "build_download_request",
    "download_key_of",
    "build_share_answer_payload",
    "parse_share_answer_payload",
    "GROUP_SHARE_MARK",
    "build_group_share_text",
    "parse_group_share_text",
    "build_group_share_datagram",
]

#: 群文本消息 = **基础命令 ``0x23`` | 加密位 ``0x400000``**。
#: 反汇编出处 ``FUN_00912D90``（群聊窗「发送」的直接下游）里连着两条：
#: ``*(this+0x920C) = 0x23; *(this+0x920C) |= 0x400000;`` —— 所以按完整命令号
#: ``4194339`` 扫立即数**永远扫不到**（这就是当年"构造点找不到"的真相）。
#: 接收侧按 ``cmd & 0xff`` 分派（``case 0x23``），加密位单独判。
CMD_GROUP_TEXT = 0x400023

#: 群心跳 / 空正文。原生版本周期性群发，正文为空。
CMD_GROUP_HEARTBEAT = 0x2000C9

#: 另一种空正文明文命令（旧版本用）。
CMD_GROUP_EMPTY = 0x00C6

#: 键交换 / 握手：``QUNMSGMARK#<gid>#<hex8>#<hex8>#``。
CMD_GROUP_KEYX = 0x00CA

#: **群成员退群通知**（200）。``dist_v112`` 抓包定案（§2.97）：
#: ``QUNMSGMARK#<gid>_<seq>#(主机名)(MAC) 离开了此群.``，封套第 6 段 = 80
#: （密文长度），用 Ver 段那个 MAC 当密钥、CBC 32 字节就能解开。
#:
#: ★ 它和群文本共用同一套封套与 ``QUNMSGMARK`` 明文头，所以 ``parse_datagram``
#:   能正常解出来（``kind='text'``）—— 真正的坎在分流：命令号不是
#:   ``0x400023`` 的话就会落到"不是文本就丢"那一支，**静默消失**。
CMD_GROUP_LEAVE = 0x00C8

#: 明文固定前缀。解密的**唯一硬判据** —— 密钥错时它不会出现。
GROUP_MARK = b"QUNMSGMARK#"

#: 原版默认字体标记（58 字节）。数字依次是字号/字重/…/字符集/字体名/颜色，
#: 我们暂不解析，原样回带即可被原版正常显示。
DEFAULT_FONT_MARK = "{/font;-16 0 0 0 400 0 0 0 134 0 0 2 32 微软雅黑 8404992;}"

#: 群消息的组播地址（与成员发现的 224.0.0.1 是两回事）。
GROUP_MULTICAST_ADDR = "226.81.9.8"

#: Ver 段里那个 ``4000``（配置版本），原版固定发这个。
GROUP_PAYLOAD_CLOCK = 4000

#: 载荷之外的兜底上限，防畸形报文把内存吃光。
MAX_PAYLOAD_BYTES = 64 * 1024


# ---------------------------------------------------------------- 载荷明文

def build_plaintext(gid: str, seq: int, text: str = "",
                    font_mark: str = DEFAULT_FONT_MARK) -> bytes:
    """拼载荷明文（未加密）。

    :param gid: 群内部标识，8 位十六进制小写，如 ``4422a61d``。
    :param seq: 去重用的序号，同一发送方内应单调递增。
    :param text: 正文，GBK 编码；空串表示心跳/空消息。
    :param font_mark: 字体标记，普通消息必须带，空正文时原版也没带。
    """
    head = b"%s%s_%d#" % (GROUP_MARK, gid.encode("ascii"), seq)
    body = text.encode(LEGACY_ENCODING, errors="replace")
    if body:
        body += font_mark.encode(LEGACY_ENCODING, errors="replace")
    return head + body + b"\x00"


def parse_plaintext(plain: bytes) -> tuple[str, str, int, str]:
    """解析载荷明文，返回 ``(kind, gid, seq, text)``。

    ``kind`` 取 ``"text"`` / ``"empty"`` / ``"keyx"``。解析不出来就抛
    :class:`ValueError` —— 调用方据此判定"密钥不对或不是群消息"。
    """
    if not plain.startswith(GROUP_MARK):
        raise ValueError("没有 QUNMSGMARK 前缀（密钥不对或不是群消息）")
    rest = plain[len(GROUP_MARK):]

    # 群标识通告 / 键交换：``QUNMSGMARK#<gid>[#<hex8>[#<hex8>]]#``
    #
    # ★ 1.8.13：**段数不固定**。2026-11-07 抓包里原版对新建的 666666 群只发
    #   一段（``QUNMSGMARK#32e93365#``），老样本是三段
    #   （``QUNMSGMARK#4422a61d#7ffc5fef#ebd12857#``）。原先写死 ``>= 3``，
    #   单段的那种会掉进下面的 ``<gid>_<seq>`` 分支、因为找不到 ``_`` 抛
    #   ValueError ⇒ **整条 0xCA 被静默丢掉**。
    parts = rest.split(b"#", 3)
    first = parts[0]
    if (len(parts) >= 2 and b"_" not in first and len(first) == 8
            and all(c in b"0123456789abcdefABCDEF" for c in first)):
        gid = first.decode("ascii", "replace")
        nums = [p.split(b"\x00", 1)[0].decode("latin1").strip()
                for p in parts[1:3]]
        return "keyx", gid, 0, "#".join(n for n in nums if n)

    gid_seq, sep, after = rest.partition(b"#")
    if not sep:
        raise ValueError("载荷缺少 '#' 分隔")
    gid_raw, sep2, seq_raw = gid_seq.partition(b"_")
    if not sep2:
        raise ValueError("载荷缺少 '_' 分隔（不是 <gid>_<seq> 形状）")
    try:
        seq = int(seq_raw)
    except ValueError:
        raise ValueError("seq 不是数字：%r" % seq_raw[:16]) from None

    # 正文 + 末尾的字体标记。字体标记一定在最后，找不到就整段当正文。
    idx = after.find(b"{/font;")
    if idx >= 0:
        text_bytes = after[:idx]
    else:
        text_bytes = linx_unpad_strict(after).strip(b"\x00")

    text = text_bytes.decode(LEGACY_ENCODING, errors="replace")
    return ("text" if text else "empty"), gid_raw.decode("ascii", "replace"), seq, text


#: ``0xC8`` 正文的后半句（原版措辞，标点也要抄）。
LEAVE_SUFFIX = " 离开了此群."


def build_leave_text(host: str, mac: str) -> str:
    """拼 ``0xC8`` 的正文：``(主机名)(MAC) 离开了此群.``（§2.97 实测形状）。

    ★ 两个括号段是**离开的那个人**的身份，MAC 与报文 Ver 段那个值相同。
    ★ 构包时**必须** ``font_mark=""``：实测原版 0xC8 的明文是
      ``QUNMSGMARK#<gid>_<seq>#(…)(…) 离开了此群.\\x00``，**没有** 58 字节
      字体标记 —— 带上它整包长度就变了（原版那条密文长度是 80）。
    """
    return "(%s)(%s)%s" % (
        (host or "").strip(), (mac or "").strip().upper(), LEAVE_SUFFIX,
    )


def parse_leave_text(text: str) -> tuple[str, str, str]:
    """拆 ``0xC8`` 成员变动通知的正文，返回 ``(主机名, MAC, 后半句)``。

    实测原文（``dist_v112``，GBK 解出来）：

        ``(PC-PEER)(1A1B1C1D1E1F) 离开了此群.``

    ``主机名`` / ``MAC`` 是**离开的那个人**的身份（和报文 Ver 段那个 MAC
    是同一个值），后半句是原版自己的措辞。形状对不上时三项退化为
    ``("", "", 原文)`` —— 界面照原样显示，绝不因为拆不出来就把通知吞掉。
    """
    s = (text or "").strip()
    host = mac = ""
    if s.startswith("("):
        end = s.find(")")
        if end > 0:
            host = s[1:end].strip()
            rest = s[end + 1:]
            if rest.startswith("("):
                end2 = rest.find(")")
                if end2 > 0:
                    mac = rest[1:end2].strip()
                    rest = rest[end2 + 1:]
            s = rest.strip()
    return host, mac.upper(), s


def parse_share_plaintext(plain: bytes) -> tuple[str, int, str]:
    """解**群共享报文**（``0x9A`` / ``0xAC``）的明文头，返回 ``(gid, seq, text)``。

    ★ 两种头都必须认（Ghidra 已定案，1.8.8 修正）：

    ==========================================  ==============================
    命令                                        明文头
    ==========================================  ==============================
    ``0x9A`` 打开群共享窗 / 刷新                ``QUNMSGMARK#<gid>_<seq>#``
    ``0xAC`` 清单 / ``item.add`` 条目变化       ``QUNMSGMARK#<gid>#``（**无 _seq**）
    ==========================================  ==============================

    出处：``FUN_007ff090`` @ 23975 构 ``"%s#%08x_%d#"``；``item.add`` 构造点
    @ 21981 构 ``"%s#%08x#"``。

    1.8.7 把这两条一起丢给 :func:`parse_plaintext`，而后者硬性要求
    ``<gid>_<seq>`` —— 于是**原版 0xAC 整包解析失败**，`parse_datagram`
    返回 ``None``，报文被当成"不是群消息"静默丢掉，连取证样本都留不下。
    这就是"原版设置的群共享复刻版看不见"在协议层的真因。
    """
    if not plain.startswith(GROUP_MARK):
        raise ValueError("没有 QUNMSGMARK 前缀（密钥不对或不是群共享报文）")
    rest = plain[len(GROUP_MARK):]
    gid_seq, sep, after = rest.partition(b"#")
    if not sep:
        raise ValueError("群共享明文缺少 '#' 分隔")
    gid_raw, sep2, seq_raw = gid_seq.partition(b"_")
    gid = gid_raw.decode("ascii", "replace")
    seq = 0
    if sep2:
        try:
            seq = int(seq_raw)
        except ValueError:
            raise ValueError("群共享 seq 不是数字：%r" % seq_raw[:16]) from None
    # 清单正文：本版是 ``FQGS1#`` + ASCII JSON；原版是二进制结构（含 NUL 和
    # 非 GBK 字节）。这里只取到第一个 NUL 供上层判标记，**完整字节**留在
    # :attr:`GroupMessage.plain`，取证/后续解析都靠它。
    head = after.split(b"\x00", 1)[0]
    return gid, seq, head.decode(LEGACY_ENCODING, errors="replace")


def linx_unpad_strict(data: bytes) -> bytes:
    """去填充，但**只在尾部确实是合法填充时**才动手。

    空正文消息的明文是 ``QUNMSGMARK#<gid>_<seq>#`` + ``\\x00`` + 3 个 ``0x03``；
    按"最后 3 个字节都是 0x03"能认出来。正文以 ``0x01``~``0x08`` 结尾时
    会被误剥 —— 这个歧义原版自己也有（它按长度算，不按内容猜），
    我们用"剥完仍为空 或 剥完不以填充字节结尾"来收敛。
    """
    if not data:
        return data
    count = data[-1]
    if 1 <= count <= BLOCK_SIZE and data[-count:] == bytes([count]) * count:
        return data[:-count]
    return data


# ---------------------------------------------------------------- 加密

#: 密钥实例缓存。
#:
#: Blowfish 的密钥表初始化要做 521 次自加密（约 4 ms），而收发一条消息只需要
#: 十几轮 —— 不缓存的话 99% 的时间都花在重复建表上。同一台机器的 key 恒定，
#: 所以命中率极高。群心跳是周期性的，这个缓存不是可选项。
_CIPHER_CACHE: dict[bytes, Blowfish] = {}
_CIPHER_CACHE_MAX = 32


def _cipher(key: bytes) -> Blowfish:
    bf = _CIPHER_CACHE.get(key)
    if bf is None:
        bf = Blowfish(key)
        if len(_CIPHER_CACHE) >= _CIPHER_CACHE_MAX:
            _CIPHER_CACHE.pop(next(iter(_CIPHER_CACHE)))
        _CIPHER_CACHE[key] = bf
    return bf


def encrypt_payload(key: bytes, plain: bytes, *, pad: bool = True) -> bytes:
    """把明文补齐并 CBC 加密（IV = 0）。"""
    buf = linx_pad(plain) if pad else plain
    return _cipher(key).encrypt_cbc(buf)


def decrypt_payload(key: bytes, cipher: bytes) -> bytes:
    """CBC 解密并去填充。密钥错时返回的是随机字节，调用方须自己校验前缀。"""
    usable = len(cipher) - len(cipher) % BLOCK_SIZE
    if not usable:
        return b""
    return linx_unpad(_cipher(key).decrypt_cbc(cipher[:usable]))


# ---------------------------------------------------------------- 整包

@dataclass
class GroupMessage:
    """一条已解析的群报文。"""

    command: int
    key: str = ""                 # 发送方 MAC 串（= 密钥）
    sender_name: str = ""
    sender_host: str = ""
    packet_no: int = 0
    gid: str = ""
    seq: int = 0
    text: str = ""
    kind: str = "text"
    #: 解密并去填充后的**完整明文字节**。群共享清单（尤其原版的二进制格式）
    #: 不能只留 ``text``：正文里有 ``#`` / ``\\x00`` / 非 GBK 字节，转成 str
    #: 会把结构毁掉。取证和后续解析都靠这个字段。
    plain: bytes = field(default=b"", repr=False)
    raw_payload: bytes = field(default=b"", repr=False)

    @property
    def is_empty(self) -> bool:
        return self.kind != "text" or not self.text


def looks_like_group_payload(tail: bytes) -> bool:
    """封套第 8 段（``9:<报文号>:<昵称>:<主机>:<命令>:<载荷>``）是群通道的吗。

    ★ 1.8.29（2026-11-14 用户实测）：**明文群报文必须靠载荷形状认，不能靠
      "密文长度 > 0"**。``0x9B``/``0x9C`` 是 ``encrypt=False`` 发的，Ver 段第 6
      字段（密文长度）= **0**，和普通 IPMSG 报文一模一样 —— 只按长度分流，这几条
      会掉进单播分支当"未知命令"：

          暂未处理的命令 UNKNOWN_0x9C(0x0000009C) 来自 172.24.28.89

      现象就是"原版点下载，本版没反应"。判据加固后，明文 ``0x9C`` 能正常走到
      ``on_group_share_download``。
    """
    fields = tail.split(b":", 5)
    if len(fields) < 5:
        return False
    try:
        cmd = int(fields[4])
    except ValueError:
        return False
    if (cmd & 0xFF) in GROUP_CMD_BASES:
        return True
    payload = fields[5] if len(fields) > 5 else b""
    if payload.startswith(GROUP_SHARE_MARK.encode("ascii")):
        return True
    head = payload[:8]
    if len(head) == 8 and all(c in b"0123456789abcdef" for c in head):
        return payload[8:10] == b"**"      # ``<gid8hex>**<...>`` 也是群载荷
    return False


def group_command_of(raw: bytes) -> int | None:
    """只拆封套 + 5 段头取命令号，**不解密、不校验载荷**。

    群共享这类报文即使解密失败、或明文形状从来没见过，也得能认出命令号并把
    **完整 UDP 原件**落盘 —— 否则原版私有清单格式永远取不到样本（1.8.7 就是
    这样把 0xAC 悄悄丢掉的）。
    """
    parts = raw.split(b"#", 7)
    if len(parts) != 8:
        return None
    fields = parts[7].split(b":", 5)
    if len(fields) < 5:
        return None
    try:
        return int(fields[4])
    except ValueError:
        return None


def _ver_segment(mac: str, payload_len: int, flag: int = 128,
                 clock: int = GROUP_PAYLOAD_CLOCK, tail: str = "9") -> str:
    """拼飞秋私有 Ver 段。

    与 :func:`linx.protocol.constants.feiq_version_string` 的区别是
    **第 6 个字段要填密文长度**（普通消息那里恒为 0）。
    """
    return f"1_lbt6_0#{flag}#{mac}#0#0#{payload_len}#{clock}#{tail}"


def build_datagram(nick: str, host: str, mac: str, gid: str, seq: int,
                   text: str, *, packet_no: int = 0,
                   command: int = CMD_GROUP_TEXT,
                   font_mark: str = DEFAULT_FONT_MARK,
                   plain_override: "str | bytes | None" = None,
                   encrypt: bool = True,
                   flag: int = 128) -> bytes:
    """构造一条可直接 UDP 发出去的群消息。

    :param mac: 发送方 MAC 串（12 位大写十六进制）。**同时是加密密钥**，
        并且会明文出现在报文里 —— 接收端就是靠它来解密的。
        同一个群里每个成员应该各不相同，否则会被占位/回环过滤。
    :param plain_override: 直接指定**明文**，跳过 ``QUNMSGMARK#<gid>_<seq>#``
        那套头。``0x9b`` 应答就是这个形状（``<gid>**<清单>``），
        见 :func:`build_share_answer_native`。除 ``str`` 外也接受 ``bytes``
        （清单正文是 GBK 字节流，中间带 ``::``/``||``，按 str 转一道没必要）。
    :param encrypt: ``False`` ⇒ **不加密**，Ver 段第 6 字段（密文长度）写
        ``0``，命令号后面直接跟明文（§2.116）。

        ★ 原版的 ``0x9B`` 就是这样发的（实证报文 ``...#0#0#0#4000#9:...#``）。
        以前我们一律加密，原版收到全是乱码 —— 这是"群共享两版不通"的
        最后一层原因。本版**收**的时候两种都认，所以老报文不受影响。
    :param flag: Ver 段第 2 段的"能力/标志"字段，默认 ``128``（本版历史值）。
        ★★ 1.9.47（§2.200）：原版发**群图分块**时这里填 ``262272``（``0x40080``），
        实测见 ``_ref/cap_grpimg_v166``：原版（MAC ``0F0E0D0C0B0A``）的 58 条
        ``0xC0`` 与 1 条占位全是 ``262272``；我们（MAC ``A1B2C3D4E5F6``）同期
        发的群报文全是 ``128``。群图分块必须用原版的值 —— 这是唯一还没对齐的
        字段，见 :data:`linx.protocol.inline_image.GROUP_IMAGE_FLAG`。
    """
    if plain_override is not None:
        if isinstance(plain_override, (bytes, bytearray)):
            plain = bytes(plain_override)
        else:
            plain = plain_override.encode(LEGACY_ENCODING, "replace")
    else:
        plain = build_plaintext(gid, seq, text, font_mark)
    key = mac.encode("ascii")
    cipher = encrypt_payload(key, plain) if encrypt else plain
    if packet_no <= 0:
        packet_no = _next_packet_no()

    ver = _ver_segment(mac, len(cipher) if encrypt else 0, flag=flag)
    try:
        head = "%s:%d:%s:%s:%d:" % (
            ver, packet_no, _clean(nick), _clean(host), command,
        )
        head_bytes = head.encode(LEGACY_ENCODING)
    except UnicodeEncodeError:  # pragma: no cover - errors="replace" 已兜住
        head_bytes = head.encode(LEGACY_ENCODING, "replace")
    return head_bytes + cipher


def _clean(value: str) -> str:
    """昵称/主机名里不能有分隔符，否则整包字段错位。"""
    return (value or "").replace(":", "").replace("#", "").replace("\x00", "")


def _next_packet_no() -> int:
    """报文号 = Unix 秒 + 单调递增修正（与经典 IPMSG 共用一套计数器）。

    ★★ 1.8.37（§2.125）：这里以前是 ``random.randrange(1, 1 << 30)`` ——
    实测产出 ``81977141``，相当于 1972 年的时间戳；而原版 0x9A 的报文号是
    ``1794770267``（2026-11-15 的 ``time()``）。2026-11-15 抓到两个原版之间
    的 0x9A/0x9B 原件后逐字段比对：**封套其余字段完全一致**，只有这个号差了
    一个时代 ⇒ 原版把我们的 0x9A 当旧报文静默丢，连 0xCC 都不回。
    0x9B 是明文且不带这个约束，所以「原版看我们、还能下载」一直是通的。

    复用 ``packet.next_packet_no()`` 既对齐原版量级，又保证群报文和单播报文
    不会撞号（同一个全局计数器 + thread lock）。
    """
    return _classic_packet_no()


def parse_datagram(raw: bytes) -> GroupMessage | None:
    """从一整条 UDP 报文字节里解出群消息。不是群消息就返回 ``None``。

    ★ 必须按**字节**切，不能用 ``Packet.extra``：载荷是二进制，含 ``#``、
    ``:``、``\\x00``，按字符串解会被截断或错位。
    """
    # 封套 7 个 '#'，之后是 5 段头 + 二进制
    parts = raw.split(b"#", 7)
    if len(parts) != 8:
        return None
    try:
        payload_len = int(parts[5])
    except ValueError:
        return None

    # parts[7] = "9:报文号:昵称:主机名:命令号:<密文>"
    fields = parts[7].split(b":", 5)
    if len(fields) != 6:
        return None
    try:
        packet_no = int(fields[1])
        command = int(fields[4])
    except ValueError:
        return None

    key = parts[2].decode("ascii", "replace")
    if not key:
        return None

    cipher = fields[5]
    # ★ 2026-11-14（§2.116）：Ver 段第 6 字段 = **0** 表示这一条根本没过
    #   Blowfish，命令号后面直接跟明文（原版的 0x9B 就是这样发的）。
    #   以前这里无条件 `decrypt_payload`，于是真正的 0x9B 被解成一堆乱码、
    #   在 `except` 里判 None 丢掉 —— "原版从来不回 0x9B"就是这么来的。
    encrypted = payload_len > 0
    if encrypted:
        cipher = cipher[:payload_len]
    if not cipher:
        return None

    msg = GroupMessage(
        command=command,
        key=key,
        sender_name=fields[2].decode(LEGACY_ENCODING, "replace"),
        sender_host=fields[3].decode(LEGACY_ENCODING, "replace"),
        packet_no=packet_no,
        raw_payload=cipher,
    )
    try:
        plain = decrypt_payload(key.encode("ascii"), cipher) if encrypted else cipher
        if command == CMD_GROUP_SHARE_ANSWER:
            # ★ 0x9B 的明文是 ``<gid>**<清单>``，**没有** QUNMSGMARK 头（§2.103）。
            gid, text = parse_share_answer_payload(plain)
            seq = 0
            kind = "share"
        elif command == CMD_GROUP_SHARE_DOWNLOAD:
            # ★ 0x9C 的明文是 ``<gid>**<序号>_<时:分>``（§2.117），``text`` 就是
            #   那个 key —— 不带文件名，所以下载必须回查 0x9B 里同一序号的条目。
            gid, text = parse_download_request(plain)
            seq = 0
            kind = "share"
        elif command in (CMD_GROUP_SHARE_REQ, CMD_GROUP_SHARE_LIST):
            # ★ 0xAC 的头没有 ``_seq``，不能走群聊消息的严格解析（§2.94）。
            gid, seq, text = parse_share_plaintext(plain)
            kind = "share"
        else:
            kind, gid, seq, text = parse_plaintext(plain)
    except (ValueError, UnicodeError):
        return None
    msg.kind, msg.gid, msg.seq, msg.text = kind, gid, seq, text
    msg.plain = plain
    return msg


# ---------------------------------------------------------------- 群共享清单（1.8.7，§2.93）
#
# 反汇编 ``FUN_007ff090``（原版**打开「群共享文件」窗口**）：
#
#   FUN_0066f2f0(&buf, "%s#%08x_%d#", "QUNMSGMARK", gid, GetTickCount()+rand(1,100));
#   ... Blowfish 加密 ...
#   FUN_0085b390(0x9a, buf, ...)                 // 广播/组播一份
#   FUN_0085b2b0(member_ip, 0x9a, buf, ...)     // 再逐成员单播
#
# ``item.add`` 那个构造点用 ``QUNMSGMARK#<gid>#`` + 命令 ``0xac``(172)。
# ⇒ 0x9A = "请给我这个群的共享清单"，0xAC = "群共享清单/条目有变化"。
#
# ★★ 2026-11-10 更正（README §2.102）：这两条**不是**用"发送方 MAC 串"当密钥。
#   反汇编把 0x9A 的加密路径逐条走完：
#       0x7FF845  call [edx+0x74]        ; 主窗 vtable，取通道对象
#       0x7FF84A  mov ecx, [eax+0x550]   ; ★ 密钥持有者 = 0x85E310 的 this
#       0x7FF850  call 0x85E310          ; Blowfish 封装
#   而在 0x85E310 内部：
#       0x85E36C  add  ecx, 0xf8         ; 密钥就在 this+0xf8
#       0x85E373  call strlen
#       0x85E42C  cmp  eax, 0xf / jg     ; ★ 只取前 15 个字符
#   那个字段是 ``char[16]``（由 0x85B390 的 +0xf4 / +0xf8 / +0x108 布局反推，
#   0x108-0xf8 == 16），所以 15 这个上限不是巧合。
#   ⚠ 也就是说：**原版 0x9A/0xAC 的密钥来源与群消息（MAC 串）不同**，
#     我们用 MAC 去解原版的这两条一定得到乱码 —— 这是已知边界，不是 bug。
#   ⚠ 但本版**自己之间**的 0x9A/0xAC 仍然用 MAC 串，是自洽的、不能改；
#     ``decrypt_payload(key=发送方MAC)`` 那条通路继续保留。
#   已用判真预言机 ``Blowfish(K).encrypt_block(b"QUNMSGMA") == a60571823ded42e8``
#   逐一判死：exe 常量串 / MAC 各形态（含 ``(MAC)``）/ 主机名 / 用户名 / IP /
#   空密钥 / 共享密码 —— 全 0 命中。要真正互通得先拿到运行时内存里的那个值。
#
# ⚠ 诚实边界：原版**回复清单**用的二进制结构尚未取证（Ghidra 接收侧解出的
#   ``616 字节群资料 + N×16 字节条目`` 是群资料/成员表，不是文件清单）。
#   所以本版同步清单时在明文头后挂一段带标记的 ASCII JSON：原版看不懂会忽略
#   （不会污染群聊天），两个本版之间能完整互通。等虚机抓包拿到原版清单格式，
#   只要在 service 的 0xAC 分支补一个解析函数即可，不用动这套收发骨架。
# ----------------------------------------------------------------

# ★★★ 2026-11-10 深夜定案（README §2.103）：**请求/应答的配对找到了**。
#   群通道的收包总入口是 ``FUN_006f74f0``，它在 ``0x6f76f9`` 处做命令分派：
#
#       006f76f9  mov  edx, [ebp-0x8064]      ; 消息结构 +0x10c = 命令号
#       006f76ff  and  edx, 0xff              ; ★ 只取低 8 位
#       006f7711  sub  eax, 1                 ; 索引 = 命令号 - 1
#       006f771a  cmp  [ebp-0x90ec], 0xfa     ; 0xfb 个槽位
#       006f7730  movzx edx, byte ptr [ecx+0x7010c0]   ; 字节表 @0x7010c0
#       006f7737  jmp  dword ptr [edx*4+0x700f4c]      ; 跳转表 @0x700f4c
#
#   把两张表读出来就得到**整本命令册**（0x90~0x9e、0xa0~0xad 全对上共享/群）：
#
#       0x9a -> 0x6fd538     0x9b -> 0x6fd7da     0xac -> 0x6ee710
#
#   ① ``0x9a`` 的处理器会**回 ``0x9b``**（0x6fd776 ``push 0x9b`` → 0x85afa0），
#      载荷 = ``sprintf("%08x**%s", gid, 清单文本)``（格式串 0xe8a170，UTF-16）。
#   ② ``0x9b`` 的处理器按 ``"**"`` 拆（UTF-16 常量 0xe89948 = ``**``），
#      第 1 段 atoi 回 gid、第 2 段是清单正文。
#   ③ ``0xac`` 的处理器回的**不是 0xac**，而是 ``push 0x2000ad``（0x6eeff4）
#      —— 载荷 616 字节（``push 0x268``）= 群资料，与 C9 那份 617 字节同源。
#
#   ⇒ **"原版为什么不回 0xAC" 的答案是：它回 0x9B。** 我们等 0xAC 永远等不到。
#   ⇒ 0xAC 也不是"清单有变化"的通告，而是**要群资料的请求**（答 0x2000AD）。

#: 打开群共享窗 / 点「刷新」：请求共享清单（原版 ``0x9a``）。
CMD_GROUP_SHARE_REQ = 0x9A          # 154
#: ★ 请求的**应答**：``<gid 8位十六进制>**<清单正文>``（原版 ``0x9b``）。
#: 注意它**没有** ``QUNMSGMARK#`` 前缀，也不是 ``<gid>_<seq>`` 形状。
CMD_GROUP_SHARE_ANSWER = 0x9B       # 155
#: 请求群资料（原版 ``0xac``，``item.add`` 构造点）。应答是 :data:`CMD_GROUP_INFO_ANSWER`。
CMD_GROUP_SHARE_LIST = 0xAC         # 172（历史命名，语义实为"要群资料"）
#: ``0xac`` 的应答：群资料明文（616 字节，同 ``group_invite.INFO_LEN`` 那一份）。
CMD_GROUP_INFO_ANSWER = 0x2000AD    # 2097325
#: 走群通道（私有封套）的命令**基址**集合 —— 用来把"明文群报文"和普通 IPMSG
#: 报文分开（见 :func:`looks_like_group_payload`）。``0x9D`` 是 ``0x9C`` 的应答。
GROUP_CMD_BASES = frozenset({0x9A, 0x9B, 0x9C, 0x9D, 0xAC, 0xAD})
#: ★★ 2026-11-14 抓包实证（§2.117）：**下载群里某个共享条目**的请求。
#:
#: 载荷是明文（封套第 6 段 = 0）``<gid8hex>**<条目序号>_<修改时间的时:分>``，
#: 例：``cdd364b1**2_10:24``（对应清单里 ``2::本机网络.txt::1::93::2014-07-09
#: 10:24:04::0``）。**30 字节，没有文件名** —— 所以「序号」必须原样保留，
#: 它是唯一定位手段；时:分用来防止序号被复用后下载到旧文件。
CMD_GROUP_SHARE_DOWNLOAD = 0x9C     # 156

#: ★★ 1.8.39（§2.127）「最后一试」：**内置一条原版自己的 0x9A 密文凭证**。
#:
#: 取自 ``_ref/cap_two_orig/001_grp154_172.25.0.1.bin``（本机原版 B 发的
#: 107 字节 ``0x9A`` 原件）的第 6 段载荷，33 字节；封套第 6 字段声明 32。
#: 真机对照实验（``tools/_9a_diff_probe.py``）：静默基线 0 回包；把这段密文
#: 发给虚机原版 A ⇒ 5/5 回 ``0xCC``；换成我们自己加密的密文 ⇒ 0/5；
#: 换掉头、只留这段密文 ⇒ 5/5。所以它是**被原版受理的凭证**。
#:
#: ⚠ 这是抓包实证的**固定值**，不是我们推导出来的密钥；换网卡 / 换机器 /
#:   原版重启后可能失效。之前都是从**临时端口**发探针，只拿到 ``0xCC``、
#:   没拿到 ``0x9B``；1.8.39 改由程序自己绑定的 2425 走 ``service`` 发送
#:   链路，把「源端口 / 身份上下文」这个变量一并补上。
#:
#: ★★ 1.8.41（§2.130）：**四条一起留，逐轮轮换**。2026-11-15 把抓包里 B
#:   连发的四条 0x9A 逐字节比过：前 16 字节全是
#:   ``84dded779b58e8d8f6822535b55903bd``，后 16 字节每条都不同 ——
#:   CBC(IV=0) 下这正是 ``QUNMSGMARK#<gid>_<seq>#`` 里 **seq 递增**的形状。
#:   也就是说 1.8.39 内置的那一条只是**某一个固定 seq**，此后每一轮刷新都在
#:   重发同一条报文；原版按 (发送方, gid, seq) 去重，第二次起就静默吞掉
#:   （v140 第一轮回了 0x9B、第二轮就没回；v141 802 行日志 0 条 0x9B）。
#:   ⚠ 密钥仍是 §2.115 那个拿不到的运行期值（试过 37 个候选、文献里 59.6 万
#:   个也是 0 命中），所以**没法自己生成新的 seq**，只能把手上这四条真实
#:   密文轮着用。A 自己发的 0x9A 首块是 ``3c669dd483b56fec``、和 B 的
#:   ``84dded779b58e8d8`` 不同 ⇒ 密钥是**每机一份**，别拿 A 的来凑数。
ORIGINAL_SHARE_REQ_CREDENTIALS: tuple[bytes, ...] = tuple(
    bytes.fromhex(h) for h in (
        # _ref/cap_two_orig/001_grp154_172.25.0.1.bin
        "84dded779b58e8d8f6822535b55903bdd861a75c253c00e0a93d77444281ae57fa",
        # _ref/cap_two_orig/006_grp154_172.25.0.1.bin
        "84dded779b58e8d8f6822535b55903bd12e56280dda2f6296597111bcfa0e48500",
        # _ref/cap_two_orig/011_grp154_172.25.0.1.bin
        "84dded779b58e8d8f6822535b55903bde9c892953aaea5d685ff62808958f27d00",
        # _ref/cap_two_orig/016_grp154_172.25.0.1.bin
        "84dded779b58e8d8f6822535b55903bdffe1e5654f7c9e96f6a83353173dd6e000",
    )
)

#: 向后兼容 1.8.39 的旧名字（既有测试 / 外部脚本都引用它）。
ORIGINAL_SHARE_REQ_CREDENTIAL = ORIGINAL_SHARE_REQ_CREDENTIALS[0]


def share_request_credential(round_no: int) -> bytes:
    """第 N 轮刷新该用哪条凭证（按抓包里真实的 seq 顺序循环）。"""
    pool = ORIGINAL_SHARE_REQ_CREDENTIALS
    return pool[round_no % len(pool)] if pool else b""

#: 应答载荷里 gid 与正文的分隔符（原版 UTF-16 常量 ``0xe89948``）。
SHARE_ANSWER_SEP = "**"

#: 下载请求里「序号」与「时:分」之间的分隔符（实证 ``2_10:24``）。
DOWNLOAD_KEY_SEP = "_"

#: 本版清单正文的固定标记：收到不带它的 0x9B 报文就知道是原版的清单格式。
GROUP_SHARE_MARK = "FQGS1#"


def build_group_share_text(entries: list[dict]) -> str:
    """把 7 键共享条目编成一段纯 ASCII 正文（中文走 ``\\uXXXX``）。"""
    safe: list[dict] = []
    for item in entries or []:
        if not isinstance(item, dict):
            continue
        safe.append(
            {
                "name": str(item.get("name") or ""),
                "kind": str(item.get("kind") or "文件"),
                "size": str(item.get("size") or "0 B"),
                "mtime": str(item.get("mtime") or ""),
                "downs": str(item.get("downs") or "0"),
                "from": str(item.get("from") or ""),
                "path": str(item.get("path") or ""),
            }
        )
    return GROUP_SHARE_MARK + json.dumps(
        safe, ensure_ascii=True, separators=(",", ":")
    )


def parse_group_share_text(text: str) -> list[dict] | None:
    """解回条目列表；不是本版清单（原版二进制/别的正文）返回 ``None``。"""
    if not (text or "").startswith(GROUP_SHARE_MARK):
        return None
    try:
        data = json.loads(text[len(GROUP_SHARE_MARK):])
    except (ValueError, TypeError):
        return None
    if not isinstance(data, list):
        return None
    out: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        out.append(
            {
                "name": name,
                "kind": str(item.get("kind") or "文件"),
                "size": str(item.get("size") or "0 B"),
                "mtime": str(item.get("mtime") or ""),
                "downs": str(item.get("downs") or "0"),
                "from": str(item.get("from") or ""),
                "path": str(item.get("path") or ""),
            }
        )
    return out


def build_share_answer_payload(gid: str, text: str) -> str:
    """拼 ``0x9b`` 应答的明文：``<gid 8位十六进制>**<清单正文>``。

    原版是 ``wsprintfW(buf, L"%08x**%s", gid, 清单)``，gid 当**整数**格式化
    （小写、补 8 位）。我们这里按同样规则拼，非 8 位十六进制的群号原样透传
    （原版也不会发这种）。
    """
    gid = (gid or "").strip().lower()
    try:
        gid = "%08x" % int(gid, 16)
    except ValueError:
        pass
    return gid + SHARE_ANSWER_SEP + (text or "")


#: ★★★ 2026-11-14 **双原版抓包实证**（§2.116）：真正跑在网线上的条目格式。
#:
#: 这是唯一可信的来源 —— 两台**原版**飞秋（虚机 ``172.24.28.89`` + 本机
#: ``172.24.16.1``）在 ``origin`` 群里互发，我们只被动收，一个字节都没构造：
#:
#: ::
#:
#:   1_lbt6_0#128#A1B2C3D4E5F6#0#0#0#4000#9:1794671841:PC:PC-DEV2:155:
#:   cdd364b1**0::Downloads::0::1078::2026-11-14 14:29:18::0
#:          ||2::本机网络.txt::1::93::2014-07-09 10:24:04::0\x00
#:
#: 由此定死六件事：
#:
#: ① **整条是明文**：Ver 段第 6 个字段（密文长度）= ``0``，命令号后面直接跟
#:    GBK 字节。以前十几轮"加密变体"全灭的根因就是这个假设错了 ——
#:    原版这条从来就没加密过，我们却一直在猜密钥。
#: ② 外层 ``%08x**%s``：群号 8 位小写十六进制 + ``**`` + 清单，无 ``QUNMSGMARK``。
#: ③ 单条 **6 段**、字段分隔 ``::``：``序号::名称::类型::大小::修改时间::下载次数``。
#: ④ **条目之间** ``||``，整条载荷末尾还有一个 ``\\x00``。
#: ⑤ **类型 0 = 目录、1 = 文件**（``Downloads`` 是 0，``本机网络.txt`` 是 1）。
#: ⑥ 大小 = 字节数（93 与磁盘上的 ``D:\\soft\\本机网络.txt`` 完全对上）；
#:    时间 = **本地时间字符串** ``%Y-%m-%d %H:%M:%S``（不是 Unix 秒）；
#:    下载次数 = 十进制；**"来自于"不在条目里** —— 由报文头的昵称/来源 IP 给出。
#:
#: 之前记的 ``%d||%s||%s||%d||%d``（5 段 / ``##`` 分隔 / UTF-16）是从 .rdata
#: 常量推出来的，**推错了**：``0xF55BD4`` 那条是同程序里另一处高度相似的格式串。
WIRE_ITEM_FMT = "%d::%s::%d::%d::%s::%d"

#: 单条**内部**字段分隔（实证 ``::``）。
WIRE_FIELD_SEP = "::"

#: **条目之间**的分隔（实证 ``||``）。
WIRE_ITEM_SEP = "||"

#: 历史遗留：1.8.25 之前"推定"的 5 段格式，只在解析旧包时兜底。
NATIVE_ITEM_FMT = "%d||%s||%s||%d||%d"

#: 历史遗留：那条格式串的条目分隔（``##``）。
NATIVE_ITEM_SEP = "##"

#: 历史遗留：那条格式串的字段分隔（``||``）。
NATIVE_FIELD_SEP = "||"

#: 旧格式（1.8.24 及以前，我们自己发过的包）仍要能解，向后兼容用。
LEGACY_ITEM_FMT = "%d::%s::%d::%s::%s::%d"

#: 原版时间格式（VA ``0xE9A0E8`` 的 UTF-16 常量）。
NATIVE_TIME_FMT = "%Y-%m-%d %H:%M:%S"

#: 原版外层格式：``<gid>**<清单>``（VA ``0xE8A170``）。
NATIVE_OUTER_FMT = "%08x**%s"


def build_share_answer_native(gid: str, entries: list[dict]) -> bytes:
    """按**原版格式**拼 ``0x9b`` 的明文，返回 **GBK 字节流**（§2.116）。

    格式全部来自 2026-11-14 两台原版互发的实测报文（见 :data:`WIRE_ITEM_FMT`
    上面那段注释），不是从反汇编常量推的：

    ::

        <gid 8位小写十六进制>**<条目>||<条目>...\\x00
        条目 = 序号::名称::类型::大小::修改时间::下载次数
        类型 = 0 目录 / 1 文件；大小 = 字节；时间 = "%Y-%m-%d %H:%M:%S"

    ★ 编码必须是 **GBK**（原版用 ``wsprintfA`` 那套 ANSI 通路）：实测报文里
    ``本机网络.txt`` 的字节是 ``b1be bbfa cdf8 c2e7 2e74 7874`` —— 单字节
    ``.txt`` 就证明它不是 UTF-16，而是本地代码页。1.8.25 按 UTF-16 发过一版，
    原版一个字都认不出来。

    :param entries: 7 键条目（name/kind/size/mtime/downs/from/path）。
        这里只用 name / kind / size / mtime / downs；
        ``from`` 不进条目（原版是从报文头的昵称取"来自于"的）。
    """
    gid = (gid or "").strip().lower()
    try:
        gid = "%08x" % int(gid, 16)
    except ValueError:
        pass
    items: list[str] = []
    for seq, item in enumerate(entries or []):
        if not isinstance(item, dict):
            continue
        name = _native_clean(str(item.get("name") or ""))
        if not name:
            continue
        # ★ 1.8.28：**优先用原始字节数**。``size`` 是给人看的格式化串
        #   （1.8.28 起本地条目是 ``2KB``/``5.1MB`` 这种原版口径），
        #   拿它反推回整数必然丢精度 —— 原版 0x9B 要的是精确字节数。
        size = _byte_size(item)
        is_dir = str(item.get("kind") or "").strip() in ("文件夹", "目录")
        kind = 0 if is_dir else 1
        stamp = _native_time_text(item.get("mtime"))
        downs = _native_int(item.get("downs"))
        items.append(WIRE_ITEM_FMT % (seq, name, kind, size, stamp, downs))
    body = WIRE_ITEM_SEP.join(items)
    text = (gid + SHARE_ANSWER_SEP + body + "\x00") if _is_hex8(gid) else (
        "00000000" + SHARE_ANSWER_SEP + body + "\x00"
    )
    return text.encode(LEGACY_ENCODING, "replace")


def _byte_size(item: dict) -> int:
    """条目里的**精确字节数**：优先 ``size_bytes``，退而求其次才去解析 ``size``。

    ★ 1.8.28：界面从 1.8.28 起按原版口径把 ``size`` 写成 ``2KB``/``5.1MB``，
    ``_native_int("5.1MB")`` 只能还原出 5347737 这种近似值，而原版 0x9B 每条
    报的是**精确字节数**（实测 ``0x10bd92`` = 1096082）。所以本地条目也带
    ``size_bytes``，这里优先取它。
    """
    raw = item.get("size_bytes")
    if isinstance(raw, int):
        return max(0, raw)
    text = str(raw or "").strip()
    if text.isdigit():
        return int(text)
    return _native_int(item.get("size"))


def _native_time_text(value) -> str:
    """条目里的时间字段是**给人看的字符串**，不是 Unix 秒（实证）。

    接受三种输入：已经是 ``"%Y-%m-%d %H:%M:%S"`` 的串（原样用）、Unix 秒
    （转成本地时间）、认不出的串（洗掉分隔符后原样用）。
    """
    if isinstance(value, (int, float)) and value:
        return _native_time_str(int(value)) or ""
    s = (value or "").strip()
    if not s:
        return ""
    if len(s) >= 10 and s[4:5] == "-" and s[7:8] == "-":
        return s[:19]                                   # 已经是时间串
    return s[:19]



def _native_clean(value: str) -> str:
    """名字/共享者里不能出现分隔符，否则整条错位。

    ``||``（字段）、``##``（条目）都要挡；``:`` 也挡掉，这样"有没有 ``::``"
    才能当成**区分新旧格式**的判据（见 :func:`parse_share_items`）。
    """
    return (
        (value or "")
        .replace("|", "_")
        .replace("#", "_")
        .replace(":", "_")
        .replace("\x00", "")
        .strip()
    )


def _native_time(value) -> int:
    """``"2026-11-13 20:00:00"`` → Unix 秒；认不出就 0（原版要整数）。"""
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value or "").strip()
    if not s:
        return 0
    for fmt in (NATIVE_TIME_FMT, "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return int(time.mktime(time.strptime(s, fmt)))
        except (ValueError, OverflowError):
            continue
    return 0


def _native_time_str(stamp: int) -> str:
    """Unix 秒 → ``"2026-11-13 20:00:00"``；0 或越界返回空串。"""
    if not stamp:
        return ""
    try:
        return time.strftime(NATIVE_TIME_FMT, time.localtime(int(stamp)))
    except (ValueError, OverflowError, OSError):
        return ""


def _is_hex8(value: str) -> bool:
    return len(value) == 8 and all(c in "0123456789abcdef" for c in value)


def _native_int(value) -> int:
    """把 ``"1.2 MB"`` / ``"12345"`` 这类大小字符串变回字节数（原版要整数）。"""
    if isinstance(value, int):
        return value
    s = str(value or "").strip()
    if not s:
        return 0
    try:
        return int(s)
    except ValueError:
        pass
    num, _, unit = s.partition(" ")
    try:
        base = float(num)
    except ValueError:
        return 0
    scale = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3}.get(unit.upper(), 1)
    return int(base * scale)


def parse_share_items(body: str) -> list[dict] | None:
    """解析**清单正文**（不含 ``<gid>**`` 前缀）。三种格式都认：

    * **网线格式**（★ 2026-11-14 双原版实测，§2.116，见 :data:`WIRE_ITEM_FMT`）：
      条目之间 ``||``，每条 6 段 ``序号::名称::类型::大小::修改时间::下载次数``；
    * **1.8.25 旧推定格式**：条目之间 ``##``，每条 ``%d||%s||%s||%d||%d``；
    * **1.8.24 及以前我们自己发的**：条目之间 ``||``，每条
      ``%d::%s::%d::%s::%s::%d``。

    三种都不是就返回 ``None``（比如本版的 ``FQGS1#`` JSON）。
    """
    text = (body or "").strip().strip("\x00").strip()
    if not text or GROUP_SHARE_MARK in text[:8]:
        return None
    items = _parse_items_wire(text)
    if items is not None:
        return items
    if NATIVE_FIELD_SEP in text and "::" not in text:
        return _parse_items_v115(text)
    return _parse_items_legacy(text) if "::" in text else None


def _parse_items_wire(text: str) -> list[dict] | None:
    """网线格式：``序号::名称::类型::大小::修改时间::下载次数``，``||`` 分条。

    ★ 和 1.8.24 那个"6 段 ``::``"只有一个位置不同：**第 4 段**。
    网线格式第 4 段是**字节数**（纯数字），旧格式第 4 段是**时间串**
    （含 ``-``）。所以 ``parts[3].isdigit()`` 就是两者的判据 —— 先按网线
    格式试，不成立再退回旧的，不会互相误伤。
    """
    if WIRE_FIELD_SEP not in text:
        return None
    out: list[dict] = []
    for chunk in text.split(WIRE_ITEM_SEP):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = chunk.split(WIRE_FIELD_SEP)
        if len(parts) < 6:
            return None
        size_txt = parts[3].strip()
        downs_txt = parts[5].strip()
        if not size_txt.isdigit() or (downs_txt and not downs_txt.isdigit()):
            return None
        try:
            kind = int(parts[2].strip() or 0)
            size = int(size_txt)
            downs = int(downs_txt) if downs_txt else 0
            item_seq = int(parts[0].strip() or 0)
        except ValueError:
            return None
        name = parts[1].strip()
        if not name:
            continue
        out.append(
            {
                # ★ 1.8.28：**序号要留着** —— 点「下载」发的 0x9C 载荷只有
                #   ``<gid>**<序号>_<时:分>``，序号就是下载句柄（§2.117 实证），
                #   而且它是**持久 id、会跳号**（FeiqCfg 里见过 0 和 2），
                #   绝不能拿行号代替。
                "seq": item_seq,
                "name": name,
                # 网线格式：0 = 目录、1 = 文件（实证，别按旧格式的反过来）
                "kind": "文件夹" if kind == 0 else "文件",
                "size": f"{size} B",
                # ★ 1.8.27：原始字节数单独留一份 —— 群共享窗按原版口径显示
                #   ``2KB``/``5.1MB``（§2.117 截图），不能靠格式化串反推
                "size_bytes": size,
                "mtime": parts[4].strip(),
                "downs": str(downs),
                # 远端条目只有名字，没有（也不该有）对端的绝对路径
                "path": "",
            }
        )
    return out or None


def _parse_items_v115(text: str) -> list[dict] | None:
    """``%d||%s||%s||%d||%d`` + ``##`` 分隔（现行格式）。"""
    out: list[dict] = []
    for chunk in text.split(NATIVE_ITEM_SEP):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = chunk.split(NATIVE_FIELD_SEP)
        if len(parts) < 5:
            return None
        try:
            kind = int(parts[0] or 0)
            size = int(parts[3] or 0)
            stamp = int(parts[4] or 0)
        except ValueError:
            return None
        name = parts[1].strip()
        if not name:
            continue
        out.append(
            {
                "name": name,
                "kind": "文件夹" if kind else "文件",
                "size": f"{size} B",
                "size_bytes": size,
                "mtime": _native_time_str(stamp),
                "downs": "0",
                "from": parts[2].strip(),
                # 远端条目的 path 在我们这儿没有意义（那是一台别的机器上的
                # 绝对路径），留空走 engine 的"按名字在自己的共享区里找"兜底
                "path": "",
            }
        )
    return out or None


def _parse_items_legacy(text: str) -> list[dict] | None:
    """1.8.24 及以前的 6 段 ``::`` 格式，保住向后兼容。"""
    out: list[dict] = []
    for chunk in text.split("||"):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = chunk.split("::")
        if len(parts) < 5:
            return None
        try:
            kind = int(parts[0] or 0)
            size = int(parts[2] or 0)
        except ValueError:
            return None
        name = parts[1].strip()
        if not name:
            continue
        out.append(
            {
                "name": name,
                "kind": "文件夹" if kind else "文件",
                "size": f"{size} B",
                "size_bytes": size,
                "mtime": parts[3],
                "downs": parts[5] if len(parts) > 5 else "0",
                "from": parts[4],
                "path": "",
            }
        )
    return out or None


def parse_share_native(plain: bytes | str) -> tuple[str, list[dict]] | None:
    """解**原版格式**的 ``0x9b`` 明文（带 ``<gid>**`` 前缀）；不符则 ``None``。

    返回 ``(gid, entries)``。
    """
    if isinstance(plain, bytes):
        s = _decode_plain_auto(plain)
    else:
        s = plain or ""
    gid, sep, body = s.partition(SHARE_ANSWER_SEP)
    if not sep:
        return None
    items = parse_share_items(body)
    if items is None:
        return None
    return gid.strip().lower(), items


def _decode_plain_auto(plain: bytes) -> str:
    """把一段群共享明文解成字符串，**自动区分 UTF-16LE 与 GBK**（§2.114）。

    原版的清单正文是 ``wsprintfW`` 拼的 UTF-16 —— 以前一律按 GBK、并按第一个
    ``\\x00`` 截断，UTF-16 的 ``'c\\x00e\\x00...'`` 于是只剩一个 ``"c"``，
    报"没有 ``**`` 分隔"直接被丢掉。判据很简单：**第 2 个字节是 0** 就是
    UTF-16LE（ASCII 为主的正文里不可能出现这种情况）。
    """
    if len(plain) >= 4 and plain[1:2] == b"\x00":
        if plain[:2] == b"\xff\xfe":
            plain = plain[2:]
        try:
            return plain.decode("utf-16-le").split("\x00", 1)[0]
        except UnicodeDecodeError:      # pragma: no cover - 半截 UTF-16
            pass
    head = plain.split(b"\x00", 1)[0]
    try:
        return head.decode(LEGACY_ENCODING)
    except UnicodeDecodeError:                       # pragma: no cover
        return head.decode("latin1", "replace")


def parse_share_answer_payload(plain: bytes | str) -> tuple[str, str]:
    """解 ``0x9b`` 的明文，返回 ``(gid, 清单正文)``。

    原版在密文里没放 ``QUNMSGMARK`` 头，只有 ``<gid>**<正文>``，所以
    :func:`parse_share_plaintext` 对它一定报"没有前缀"。

    ★ 1.8.25（§2.114）：正文可能是 **UTF-16LE**（原版自己发的就是），
    见 :func:`_decode_plain_auto`。
    """
    if isinstance(plain, bytes):
        s = _decode_plain_auto(plain)
    else:
        s = plain or ""
    gid, sep, text = s.partition(SHARE_ANSWER_SEP)
    if not sep:
        raise ValueError("0x9b 载荷里没有 '**' 分隔")
    return gid.strip().lower(), text


# ---------------------------------------------------------------- 群共享下载（§2.117）
#
# 2026-11-14 抓包实证：在虚机原版里双击共享清单中的一行，它发出一条
# ``0x9C``（156 字节命令号），93 字节、明文：
#
#   1_lbt6_0#128#0F0E0D0C0B0A#0#0#0#4000#9:1794613756:haha:PC-PEER:156:
#   cdd364b1**2_10:24\x00
#
# 对应的清单条目是 ``2::本机网络.txt::1::93::2014-07-09 10:24:04::0``。
# ⇒ key = ``<序号>_<修改时间的时:分>``：**没有文件名**，只能靠序号定位。
#   这也解释了为什么 0x9B 里的「序号」不能随手重编号 —— 它是下载的唯一句柄。
#
# ⚠ 未取证：**共享方收到 0x9C 之后回什么**。那一次同机抓包里，主机的回应既
#   没出现在组播上、也没看到 TCP 连接（它很可能单播回给请求方，而单播从本机
#   发出去不进我们自己的收包套接字）。补齐这一环的办法：让**虚机当共享方**、
#   本机原版去点下载，再从本机侧看 netstat/抓包。


def _hhmm_of(value) -> str:
    """取修改时间的 ``时:分``；认不出就用当前时间，别发空串。"""
    s = _native_time_text(value)
    if len(s) >= 16 and s[13:14] == ":":
        return s[11:16]
    return time.strftime("%H:%M")


def download_key_of(seq: int, mtime) -> str:
    """清单条目 → 下载 key：``<序号>_<时:分>``（实证 ``2_10:24``）。"""
    return "%d%s%s" % (int(seq), DOWNLOAD_KEY_SEP, _hhmm_of(mtime))


def parse_download_request(plain) -> tuple[str, str]:
    """解 ``0x9C`` 明文，返回 ``(gid, key)``；key 形如 ``2_10:24``。"""
    s = _decode_plain_auto(plain) if isinstance(plain, (bytes, bytearray)) else (plain or "")
    gid, sep, key = s.partition(SHARE_ANSWER_SEP)
    if not sep:
        raise ValueError("0x9C 载荷里没有 '**' 分隔")
    return gid.strip().lower(), key.strip()


def parse_download_key(key: str) -> tuple[int | None, str]:
    """``"2_10:24"`` → ``(2, "10:24")``；序号码认不出就给 ``None``。"""
    head, sep, hhmm = (key or "").strip().partition(DOWNLOAD_KEY_SEP)
    if not sep:
        return None, (key or "").strip()
    try:
        return int(head), hhmm.strip()
    except ValueError:
        return None, hhmm.strip()


def build_download_request(gid: str, seq: int, mtime) -> bytes:
    """组一条 ``0x9C`` 的**明文**（GBK，``\\0`` 收尾）。"""
    gid = (gid or "").strip().lower()
    try:
        gid = "%08x" % int(gid, 16)
    except ValueError:
        pass
    if not _is_hex8(gid):
        gid = "00000000"
    return (gid + SHARE_ANSWER_SEP + download_key_of(seq, mtime) + "\x00").encode(
        LEGACY_ENCODING, "replace"
    )


def build_group_share_download_datagram(
    nick: str, host: str, mac: str, gid: str, seq: int,
    item_seq: int, mtime,
) -> bytes:
    """构造一条可直接发出去的 ``0x9C``（明文，封套 MAC 用真网卡，§2.116）。"""
    return build_datagram(
        nick, host, mac, gid, seq, "",
        command=CMD_GROUP_SHARE_DOWNLOAD, font_mark="",
        plain_override=build_download_request(gid, item_seq, mtime),
        encrypt=False,
    )


def group_share_raw_payload(raw: bytes) -> bytes:
    """取出群报文**未解密**的原始载荷（``9:报文号:昵称:主机:命令:<载荷>`` 第 6 段）。

    ★ 1.8.35（§2.123）：``0x9A`` 的载荷我们解不开，但**不需要解开**也能拿它
      做成一条合法请求 —— 见 :func:`build_share_request_replay`。
    """
    parts = raw.split(b"#", 7)
    if len(parts) != 8:
        return b""
    fields = parts[7].split(b":", 5)
    if len(fields) != 6:
        return b""
    return fields[5]


def build_share_request_replay(
    nick: str, host: str, mac: str, payload: bytes, *,
    declared_len: int = 32, packet_no: int = 0,
) -> bytes:
    """把**对端自己发的 ``0x9A`` 载荷原样**装进我们的封套发回去（回声重放）。

    ★★ 1.8.35（§2.123）—— 这是"复刻版看不到原版群共享"的破局点：

    原版 ``0x9A`` 的载荷用一把我们拿不到的密钥加密（§2.115，166 组候选全错）。
    但 2026-11-14 的真机原件暴露了一个关键性质：**同一台原版在不同时间、不同
    报文里的第一密文块完全一致**。CBC + IV=0 下 ``C1 = E(P1)``，只取决于
    固定明文前缀 ``QUNMSGMAR`` 和密钥 —— 所以这把密钥是**跨会话稳定的常量**，
    不是"每次随机生成的不透明值"。

    稳定就意味着：**那段密文它自己一定解得开**。所以不用去猜密钥，
    把它自己的载荷连同我们自己的头（昵称/主机/``primary_mac()``）发回去，
    它解密 → 认出"有人在向我要清单" → 回 ``0x9B``（**明文**，我们能读）。

    :param payload: 从对端 ``0x9A`` 里原样取出的载荷（33 字节，含尾字节）。
    :param declared_len: 封套第 6 段声明的密文长度。原版自己写 **32**
        （实际发 33）—— 照抄，别写 33。
    """
    if not payload:
        return b""
    if packet_no <= 0:
        packet_no = _next_packet_no()
    ver = _ver_segment(mac, int(declared_len))
    head = "%s:%d:%s:%s:%d:" % (
        ver, packet_no, _clean(nick), _clean(host), CMD_GROUP_SHARE_REQ,
    )
    try:
        head_bytes = head.encode(LEGACY_ENCODING)
    except UnicodeEncodeError:  # pragma: no cover
        head_bytes = head.encode(LEGACY_ENCODING, "replace")
    return head_bytes + bytes(payload)


def build_group_share_datagram(
    nick: str, host: str, mac: str, gid: str, seq: int,
    entries: list[dict] | None = None, *, request: bool = False,
    answer: bool = False, encrypt: bool = True,
) -> bytes:
    """构造一条群共享报文（可直接 UDP 发出去）。

    * ``request=True`` ⇒ ``0x9A``，明文 ``QUNMSGMARK#<gid>_<seq>#``（请求清单）
    * ``answer=True``  ⇒ ``0x9B``，明文 ``<gid>**<清单>``（**应答清单**）
    * 都不给          ⇒ ``0xAC``，明文 ``QUNMSGMARK#<gid>#``（请求群资料）

    :param encrypt: 只对 ``request`` 有意义。``0x9B`` 本来就是明文（§2.116），
        ``False`` 只在"请求也按不加密发一份试试"时用（§2.118）。
    """
    if request:
        return build_datagram(
            nick, host, mac, gid, seq, "",
            command=CMD_GROUP_SHARE_REQ, font_mark="", encrypt=encrypt,
        )
    if answer:
        # ★ 2026-11-14（§2.116）：应答是**明文**（Ver 段第 6 字段 = 0），
        #   载荷 ``<gid>**<条目>||<条目>`` 走 GBK。原版就是这么发的，
        #   我们照着发才能被它认出来。
        payload = build_share_answer_native(gid, entries or [])
        return build_datagram(
            nick, host, mac, gid, seq, "",
            command=CMD_GROUP_SHARE_ANSWER, font_mark="", plain_override=payload,
            encrypt=False,
        )
    return build_datagram(
        nick, host, mac, gid, seq,
        build_group_share_text(entries or []),
        command=CMD_GROUP_SHARE_LIST, font_mark="",
    )
