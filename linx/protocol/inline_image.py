"""飞秋私有内嵌图片协议：``SENDIMAGE(0xC0) | FILEATTACHOPT`` + 512 字节分块。

★ **载荷有两种，别混**（1.9.20 / §2.160）：

* 我们单聊发的是 JPEG —— §2.25 抓到的 ``ff d8 ff e0`` 其实是**本版发出去**
  的回显，原版单聊窗能画出来，这条通道保持不动；
* 原版自己发出来的一直是自家 ``LZW!`` 压缩 DIB（§2.41），**群图 1.9.20 起
  也改用它**。分块/组帧规则两种载荷完全一样，区别只在拼出来的整图字节。

分块格式来自**真机抓包**（原版 3.0.0.1 虚机 → 本复刻版，README §2.25），不是推测：

    附加段 = "<头部>#" + "\\x00" + <这一块的 JPEG 字节>

⚠️ **尾部没有 NUL**（2026-12-19 复核 `_cap/cap.pcap` 30719 条原版单聊分块：
``\x00`` 之后的字节数恰好 == ``chunk_size``）。以前我们多发了一个尾随 ``\x00``：
原版按"实际载荷长"把它 memcpy 进 ``GlobalAlloc(total)`` 的缓冲，总量 16 字节对齐
有 padding 时被吃掉（小图没事），恰好整除时就越界 1 字节踩坏堆 → 原版闪退。

头部是 10 个 ``|`` 分隔的字段：

    <传输号 8位hex>|<总字节数>|<本块偏移>|<总块数>|<块序号(1基)>|<本块长度>|0|2|0|<8个0>#

实测样本（同一张 1366×768 截图，总长 328907 字节）::

    1fea7b37|328907|328192|643|642|512|0|2|0|00000000#
    1fea7b37|328907|328704|643|643|203|0|2|0|00000000#

三条必须照做的经验：

1. **每块发 3 遍**。实测 643 块对应 1929 个数据报，每块的重复次数**全是 3** ——
   UDP 上没有逐块 ACK，原版靠冗余换可靠性。
2. **偏移是绝对偏移**，可以乱序到达，按偏移往总缓冲里填即可。
3. 载荷是**原样 JPEG**（`ff d8 ff e0` 开头），**没有加密**。之前误判成密文，
   是因为每包只有 500 字节、还夹着 `\\x00`，看起来像噪声。

⚠️ 这条命令**不能**当 ``SENDMSG`` 处理：它的第一个附加段是上面那个头部，
不是正文；按附件清单去解只会得到一堆乱码，然后整包被丢掉（§2.24 的四个变体
就是这么全灭的）。

★★ **第 10 字段不是常量，是「会话 ID」**（§2.162 真机抓包定案）：

==================  ==========================================  ==================
场景                 分块头末尾字段                              第 7~9 字段
==================  ==========================================  ==================
单聊内嵌图           ``00000000``                                ``0|2|0``
**群聊内嵌图**       **群 gid（8 位 hex，如 ``872271e5``）**      ``0|1|0``
==================  ==========================================  ==================

真机原件（2026-11-22 13:09，原版 3.0.0.1 → 本复刻版，``_ref/cap_grpimg_v166``）::

    1e781dc8|29294|0|58|1|512|0|1|0|872271e5#

原版收端就是靠这个 gid 把 ``0xC0`` 数据挂到群消息上的。我们一直发
``00000000`` ⇒ 原版只画组播占位那枚绿色小图片图标，图本体永远出不来。
单聊通道的形状**一个字都不改**（§2.25 已真机证明原版单聊能画我们的 JPEG）。
"""

from __future__ import annotations

import os
import random
import re
import time
from dataclasses import dataclass
from typing import Optional

from . import lzw_image
from .lzw_image import LZW_MAGIC, is_lzw_image

#: 每块载荷字节数。原版实测 512。
CHUNK_SIZE = 512

#: 每块重复发送次数。原版实测 3。
REPEAT = 3

#: 单张内嵌图字节上限：对端声明的 total 不可信，超过就是坏包/恶意包。
#: 群图最大约 2800 块 ×512B ≈ 1.4MB，留足余量。
MAX_IMAGE_BYTES = 4 * 1024 * 1024

#: 头部后 3 个字段（含义未定）。**只用于发送**：实测原版对我们发的
#: ``0|2|0`` 照常逐块回执；但它自己发出来的是 ``0|1|0``（见
#: :meth:`ImageHeader.parse`）。收端不许拿这个值当校验条件（§2.37）。
CONST_FIELDS = ("0", "2", "0")

#: 群图分块头第 7~9 字段（原版真机原件是 ``0|1|0``，§2.162）。
#: 只在**群通道**用；单聊继续用 :data:`CONST_FIELDS`，别全局改。
GROUP_CONST_FIELDS = ("0", "1", "0")

#: 群图每块只发 1 遍（原版实测 58 块 / 58 条数据报），块间只留**极短**间隔。
#:
#: ★★ 1.9.46（§2.199）**纠正 1.9.43 的一个测量错误**。
#:
#:   1.9.43 写的是 ``0.218``，依据是「``_ref/cap_grpimg_v166`` 相邻间隔中位数
#:   0.218 秒」。同一份抓包重新逐条量一遍（``_report/timeline.txt``，194 条）：
#:
#:   * ``0xC0`` 分块 **58 条，首块 9.0ms、末块 70.0ms** —— 全程 **61ms**；
#:   * 相邻块间隔 **最小 1.0ms / 中位 1.0ms / 最大 2.0ms**。
#:
#:   0.218 不是块间隔，是**全量报文**的中位间隔 —— 那 194 条里有 **118 条
#:   ``0xC6`` 成员心跳**（约 218ms 一条），把中位数带偏了。原版是**喷完**
#:   58 块再去干别的，块与块之间只有 1ms。
#:
#:   代价有多大：36 块 7.8 秒、400 块 **87 秒**，而且这段时间输入区一直被
#:   占着 —— 用户报障「稍微大点的图全卡在消息编辑区半天没法发送新消息」。
#:
#:   现在按实测的 1ms 走：58 块 ≈ 60ms，400 块 ≈ 0.4 秒。**这不是"调快试试"，
#:   是回到原版自己的实测节奏**（1.9.43 之前的 0.001 反而是对的，只是当时
#:   没有证据；§2.195 里"喷太快原版只画图标"的结论来自把中位数读错，作废）。
GROUP_IMAGE_REPEAT = 1
GROUP_IMAGE_PACE = 0.002

#: 群图分块封套 Ver 段第 2 段的"能力/标志"值 —— 原版实测 **262272**（``0x40080``）。
#:
#: ★★ 1.9.47（§2.200）：这是"原版不崩、只画绿色小图标"最后一块没对齐的拼图。
#:   拿 ``_ref/cap_grpimg_v166`` 全部 194 条按 (Ver段第2段, 发送方 MAC, 命令)
#:   分组，结果干净得刺眼：
#:
#:   ======  ================  ==========  ==================
#:   条数    Ver段第2段         发送方 MAC   命令
#:   ======  ================  ==========  ==================
#:   118     128               A1B2C3D4E5F6 0xC6（我方心跳）
#:    15     128               A1B2C3D4E5F6 0x200001（我方上线）
#:     2     128               A1B2C3D4E5F6 0x400023（我方占位）
#:    58     262272            0F0E0D0C0B0A 0x6000C0（**原版分块**）
#:     1     262272            0F0E0D0C0B0A 0x400023（原版占位）
#:   ======  ================  ==========  ==================
#:
#:   也就是说：**原版发群图时整个封套都用 262272，我们一直用 128**。群文字
#:   用 128 原版照收（所以群聊一直正常），但群图分块的接收分支显然看这个值
#:   —— 填 128 时原版只把占位认成图片、分块一个都不归位，界面上就是
#:   **一行消息 + 一枚绿色小图标**（用户 2026-11-29 原话）。
#:
#:   另一处同时对齐的：分块封套是**群封套**（8 段 ``#`` + MAC），不是普通
#:   单聊封套（``ver:pktno:nick:host:cmd:``）；而且载荷**尾部没有多余 NUL**
#:   （原版 636 字节 = 头 41 + ``\0`` + 512）。三处一起才和原件逐字节同形。
GROUP_IMAGE_FLAG = 262272

#: 头部末尾那个 8 位十六进制串。**单聊恒为 0；群图是群 gid**（§2.162）。
CONST_TAIL = "00000000"

#: 头部字段个数。
HEADER_FIELDS = 10

#: 正文里的**图片占位标记**：`/~#>1fea7b37<B~`（真机抓包）。
#:
#: 这是 2026-10-18 才找到的关键一环 —— 原版发图前会先发一条普通 ``SENDMSG``，
#: 正文里就是这个标记（后面照常跟 ``{/font;…;}``）。那条消息是"图放在哪里"的
#: 槽位；只发 0xC0 分块、不发这条消息，飞秋会把数据收下、逐包回执，
#: 界面却**什么也不显示**（我们踩过这个坑）。
IMAGE_MARKER_RE = re.compile(r"/~#>(?P<tid>[0-9A-Za-z]{1,16})<B~")


def make_marker(transfer_id: str) -> str:
    """生成正文里的图片占位标记。"""
    return f"/~#>{transfer_id}<B~"


def split_marker(text: str) -> tuple[Optional[str], str]:
    """把正文拆成 ``(传输号, 去掉标记后的正文)``；没有标记时传输号为 None。"""
    match = IMAGE_MARKER_RE.search(text or "")
    if match is None:
        return None, text
    # 标记两侧的空格只留一个：原版把标记单独放在正文里，但别家实现可能
    # 写成"看图 /~#>tid<B~ 谢谢"，直接拼会留下双空格。
    before = text[: match.start()].rstrip()
    after = text[match.end() :].lstrip()
    if before and after:
        rest = f"{before} {after}"
    else:
        rest = before or after
    return match.group("tid"), rest


def parse_ack(extra: str) -> Optional[tuple[str, str]]:
    """解析回执 ``<传输号>|<数字>#``，例如 ``8735ab04|1#``。"""
    text = (extra or "").strip("\x00").strip()
    if not text.endswith("#"):
        return None
    fields = text[:-1].split("|")
    if len(fields) != 2:
        return None
    return fields[0], fields[1]


def make_ack(transfer_id: str, status: str = "1") -> str:
    return f"{transfer_id}|{status}#"


@dataclass
class ImageHeader:
    """一张图片分块报文的头部。

    ``tail`` 是**会话 ID**：单聊 ``00000000``、群聊 = 群 gid（§2.162）。
    ``const_fields`` 是头第 7~9 字段的**原始值**：1.9.21 起 ``parse()``
    会把它留下来，``format()`` 用 ``self.const_fields`` 而非全局常量 ——
    否则把原版收到的 ``0|1|0`` 重新发一遍会被静默洗成 ``0|2|0``。
    """

    transfer_id: str
    total: int
    offset: int
    chunk_total: int
    chunk_index: int
    chunk_size: int
    tail: str = CONST_TAIL
    const_fields: tuple[str, str, str] = CONST_FIELDS

    def format(self) -> str:
        return "|".join(
            [
                self.transfer_id,
                str(self.total),
                str(self.offset),
                str(self.chunk_total),
                str(self.chunk_index),
                str(self.chunk_size),
                *self.const_fields,
                self.tail,
            ]
        ) + "#"

    @classmethod
    def parse(cls, text: str) -> Optional["ImageHeader"]:
        """解析头部；结构不对就返回 None。

        **只校验"结构"，不校验那三个恒定字段的取值。** 这是 1.3.9 的教训：
        真机抓包样本里第 7 字段是 ``2``，而原版实际发来的分块是 ``1``
        （实测 172.22.20.149）：

            d9485e86|2100|0|5|1|512|0|1|0|00000000
            08c0dd6b|123848|0|242|1|512|0|1|0|00000000

        原来这里写死 ``fields[6:9] == ("0","2","0")``，于是对端每一块都被判
        "头部无法解析"、整张图被静默丢弃 —— 用户只看到占位消息，永远等不到图。
        那三个字段含义未定（README §2.25 原话），收端凭什么要求它是我抓包时
        见过的那个值？**发**的时候照旧发 ``0|2|0``（对方确实认），**收**的
        时候只要求"是三个整数"。
        """
        text = text.strip("\x00")
        if not text.endswith("#"):
            return None
        fields = text[:-1].split("|")
        if len(fields) != HEADER_FIELDS:
            return None
        transfer_id = fields[0]
        if not transfer_id or len(transfer_id) > 16:
            return None
        if any(ch not in "0123456789abcdefABCDEF" for ch in transfer_id):
            return None
        try:
            total = int(fields[1])
            offset = int(fields[2])
            chunk_total = int(fields[3])
            chunk_index = int(fields[4])
            chunk_size = int(fields[5])
            # 三个"恒定字段"实测会变（不同版本/不同图片来源发 0|2|0 或 0|1|0），
            # 只要求确实是整数，不要求等于某个具体值。
            for raw in fields[6:9]:
                int(raw)
        except ValueError:
            return None
        if (total <= 0 or total > MAX_IMAGE_BYTES
                or offset < 0 or chunk_size <= 0 or chunk_total <= 0):
            return None
        return cls(
            transfer_id=transfer_id,
            total=total,
            offset=offset,
            chunk_total=chunk_total,
            chunk_index=chunk_index,
            chunk_size=chunk_size,
            tail=fields[9],
            const_fields=tuple(fields[6:9]),
        )


def new_transfer_id() -> str:
    """生成 8 位十六进制传输号（与原版样本 ``1fea7b37`` 同形）。"""
    return f"{random.getrandbits(32):08x}"


def guess_mime(data: bytes) -> str:
    """按 magic 判图片类型，只用于给存盘文件起后缀。"""
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:2] == b"BM":
        return ".bmp"
    if data[:4] == LZW_MAGIC:
        # 飞秋自家压缩格式，落盘前会被转成 BMP（见 normalize_image）
        return ".img"
    return ".img"


def normalize_image(data: bytes) -> tuple[bytes, str]:
    """把收到的图片字节转成**能直接显示**的通用格式。

    真机（原版 3.0.0.1）发来的不是 JPEG，而是自家的 ``LZW!`` 压缩图
    （见 :mod:`linx.protocol.lzw_image`）。不转的话存盘后缀是 ``.img``、
    ``QImage`` 认不出格式、``isNull()`` 为真 —— 界面**静默**不出图，
    用户只看到"已收齐"。

    返回 ``(字节, 说明)``；说明用于写日志（空串表示原样保存）。
    """
    if not is_lzw_image(data):
        return data, ""
    bmp = lzw_image.to_bmp(data)
    if bmp is None:
        return data, "原版 LZW 解压失败，已按原始字节保存"
    width, height = lzw_image.image_size(data)
    return bmp, f"原版 LZW 图（{width}×{height}）已转 BMP"


def save_image_ex(
    data: bytes, directory: str, name_hint: str = ""
) -> tuple[str, str]:
    """落盘并返回 ``(路径, 格式说明)``。说明空串表示原样保存。"""
    blob, note = normalize_image(data)
    os.makedirs(directory, exist_ok=True)
    stamp = f"{int.from_bytes(os.urandom(4), 'big'):08x}"
    base = os.path.splitext(name_hint or "")[0] or "linx-img"
    path = os.path.join(directory, f"{base}-{stamp}{guess_mime(blob)}")
    with open(path, "wb") as fp:
        fp.write(blob)
    return path, note


def save_image(data: bytes, directory: str, name_hint: str = "") -> str:
    """把收到的图片落到 ``directory``，返回路径。

    文件名带传输号无关的随机串，避免同名覆盖；后缀按 magic 判，
    不让对端给的名字骗过我们。飞秋私有格式在这里就地转成 BMP。
    """
    return save_image_ex(data, directory, name_hint)[0]


def split_image(
    data: bytes,
    transfer_id: Optional[str] = None,
    chunk_size: int = CHUNK_SIZE,
    *,
    tail: str = CONST_TAIL,
    const_fields: tuple[str, str, str] = CONST_FIELDS,
) -> list[tuple[str, bytes]]:
    """把整张图切成分块报文，返回 ``[(头部文本, 本块字节), ...]``。

    调用方负责按 :data:`REPEAT` 重复发送（本函数**不**做重复，
    这样上层可以自己决定重发策略）。

    ``tail`` / ``const_fields`` 是 1.9.21 加的：默认保持**单聊**形状
    （``00000000`` / ``0|2|0``），群图走 :func:`split_group_image`。
    """
    if not data:
        raise ValueError("图片数据为空")
    tid = transfer_id or new_transfer_id()
    chunk_total = (len(data) + chunk_size - 1) // chunk_size
    out: list[tuple[str, bytes]] = []
    for index in range(chunk_total):
        offset = index * chunk_size
        blob = data[offset : offset + chunk_size]
        header = ImageHeader(
            transfer_id=tid,
            total=len(data),
            offset=offset,
            chunk_total=chunk_total,
            chunk_index=index + 1,
            chunk_size=len(blob),
            tail=tail,
            const_fields=const_fields,
        )
        out.append((header.format(), blob))
    return out


def split_group_image(
    data: bytes, transfer_id: str, wire_gid: str,
    const_fields: tuple[str, str, str] = GROUP_CONST_FIELDS,
) -> list[tuple[str, bytes]]:
    """群图专用：分块头**第 10 字段填群 gid**、第 7~9 字段 ``0|1|0``。

    §2.162 真机原件：``1e781dc8|29294|0|58|1|512|0|1|0|872271e5#``，
    其中 ``872271e5`` 与组播占位明文里的 gid 完全一致。原版收端靠它把
    ``0xC0`` 数据挂到群消息；填 ``00000000`` 就只画一枚绿色小图标。

    ``wire_gid`` 不合法时退回单聊的 ``00000000``，绝不把脏值发给对端。
    """
    gid = (wire_gid or "").strip().lower()
    if len(gid) != 8 or any(ch not in "0123456789abcdef" for ch in gid):
        gid = CONST_TAIL
    return split_image(
        data, transfer_id=transfer_id,
        tail=gid, const_fields=const_fields,
    )


class ChunkProgress:
    """一张**还没收齐**的图的进度快照（诊断/提示用）。

    ★ 1.9.24（§2.165）：加这个是因为真机上「图片不显示」长期只表现为
    **一条空白消息**，日志里除了一句"开始接收"什么都没有 —— 到底是
    "根本没收到块"还是"收到了但拼不满"，从现象反推不出来。
    """

    __slots__ = (
        "transfer_id", "total", "chunk_total", "blocks", "duplicates",
        "filled", "started", "last_seen", "gaps",
    )

    def __init__(
        self,
        transfer_id: str,
        total: int,
        chunk_total: int,
        blocks: int,
        duplicates: int,
        filled: int,
        started: float,
        last_seen: float,
        gaps: list[tuple[int, int]],
    ) -> None:
        self.transfer_id = transfer_id
        self.total = total
        self.chunk_total = chunk_total
        self.blocks = blocks              # 已接受的**不同**块数
        self.duplicates = duplicates      # 重复（同一块来了第二遍）次数
        self.filled = filled              # 已填字节
        self.started = started
        self.last_seen = last_seen
        self.gaps = gaps                  # [(起, 止), ...] 字节缺口，最多留 8 段

    @property
    def missing_blocks(self) -> int:
        """还差几块。块大小按 512 算，只用于给用户/日志一个可读数字。"""
        missing_bytes = self.total - self.filled
        if missing_bytes <= 0:
            return 0
        return max(1, (missing_bytes + CHUNK_SIZE - 1) // CHUNK_SIZE)

    def describe_gaps(self, limit: int = 4) -> str:
        """把缺口写成 ``76800~76894`` 这种可读形式。"""
        parts = [f"{start}~{end}" for start, end in self.gaps[:limit]]
        if len(self.gaps) > limit:
            parts.append("…")
        return ", ".join(parts) or "无"


class ImageAssembler:
    """按「对端 IP + 传输号」把分块拼回整张图。

    只做一件事：收满 ``total`` 个字节就交出去。**不做超时回收** ——
    由持有者（``FileService``）在合适时机调 :meth:`stalled` / :meth:`sweep`，
    因为只有它知道引擎的生命周期。

    ★ 1.9.24（§2.165）：``stalled()`` 只**报告**收不全的传输，**不删**半成品 ——
    对端补发（原版收不到回执会整轮重发）迟到时还能拼上、还能把图画出来。
    """

    def __init__(self) -> None:
        #: ``(ip, transfer_id) -> [bytearray, bytearray(已收标记), 已收字节数]``
        #: ⚠️ 这个三元组布局被 ``tools/_grab_inline_raw.py`` 直接读，
        #: 别改成 dataclass。
        self._parts: dict[tuple[str, str], list] = {}
        #: ``(ip, transfer_id) -> [不同块数, 重复次数, 开始时间, 最后收块时间,
        #: 总块数, 是否已提示过]``
        self._meta: dict[tuple[str, str], list] = {}
        #: 已经收齐过的传输号。**必须有** —— 原版每块发 3 遍，
        #: 收齐之后还会陆续收到同一张图剩下的重复块；不记住"这单已完成"，
        #: 那些迟到块会重新开一个永远收不满的半成品（既占内存，也永远不会释放）。
        self._done: dict[tuple[str, str], float] = {}

    def feed(
        self, ip: str, header: ImageHeader, blob: bytes
    ) -> Optional[bytes]:
        """喂一块。凑满整图时返回完整字节，否则返回 ``None``。"""
        if not blob or header.total <= 0 or header.total > MAX_IMAGE_BYTES or header.offset < 0:
            return None
        if header.offset + len(blob) > header.total:
            # 越界说明头部和载荷对不上，这包不能信
            return None
        key = (ip, header.transfer_id)
        if key in self._done:
            return None
        now = time.time()
        slot = self._parts.get(key)
        if slot is None:
            slot = [bytearray(header.total), bytearray(header.total), 0]
            self._parts[key] = slot
            self._meta[key] = [0, 0, now, now, header.chunk_total, False]
            self._trim()
        buf, flags, got = slot
        meta = self._meta.setdefault(
            key, [0, 0, now, now, header.chunk_total, False]
        )
        if len(buf) != header.total:
            # 同号不同长度：翻新重来（对端重发了整张图）
            buf = bytearray(header.total)
            flags = bytearray(header.total)
            got = 0
            slot[0], slot[1], slot[2] = buf, flags, got
            meta[0] = 0
        meta[3] = now
        if header.chunk_total > 0:
            meta[4] = header.chunk_total
        end = header.offset + len(blob)
        if flags[header.offset:end].count(1) == len(blob):
            # 重复块（原版每块发 3 遍，这是常态），直接忽略
            meta[1] += 1
            return None
        buf[header.offset:end] = blob
        for i in range(header.offset, end):
            if not flags[i]:
                flags[i] = 1
                got += 1
        slot[2] = got
        meta[0] += 1
        if got >= header.total:
            del self._parts[key]
            self._meta.pop(key, None)
            self._done[key] = now
            if len(self._done) > 256:
                # 只要够覆盖 UDP 的迟到窗口就行，不无限长
                for stale in sorted(self._done, key=self._done.get)[:128]:
                    self._done.pop(stale, None)
            return bytes(buf)
        return None

    # ------------------------------------------------------------------
    # 诊断：这张图到底差在哪
    # ------------------------------------------------------------------

    def progress(self, ip: str, transfer_id: str) -> Optional[ChunkProgress]:
        """取一张未收齐的图的进度；没有这个传输就返回 ``None``。"""
        return self._snapshot((ip, transfer_id))

    def _snapshot(self, key: tuple[str, str]) -> Optional[ChunkProgress]:
        slot = self._parts.get(key)
        meta = self._meta.get(key)
        if slot is None or meta is None:
            return None
        buf, flags, got = slot
        gaps: list[tuple[int, int]] = []
        start = None
        for i, flag in enumerate(flags):
            if not flag and start is None:
                start = i
            elif flag and start is not None:
                gaps.append((start, i))
                start = None
                if len(gaps) >= 8:
                    break
        if start is not None and len(gaps) < 8:
            gaps.append((start, len(flags)))
        return ChunkProgress(
            transfer_id=key[1],
            total=len(buf),
            chunk_total=meta[4],
            blocks=meta[0],
            duplicates=meta[1],
            filled=got,
            started=meta[2],
            last_seen=meta[3],
            gaps=gaps,
        )

    def stalled(
        self, idle: float = 6.0, now: Optional[float] = None
    ) -> list[tuple[str, str, ChunkProgress]]:
        """列出「已经 ``idle`` 秒没有新块」的传输（每单只报一次）。

        **不删半成品**：对端补发迟到时还要拼得上。真收不齐就由持有者
        在合适时机 ``sweep()`` 收尾。
        """
        moment = time.time() if now is None else now
        out: list[tuple[str, str, ChunkProgress]] = []
        for key, meta in list(self._meta.items()):
            if meta[5]:
                continue
            if moment - meta[3] < idle:
                continue
            snap = self._snapshot(key)
            if snap is None:
                continue
            meta[5] = True
            out.append((key[0], key[1], snap))
        return out

    def _trim(self, limit: int = 128) -> None:
        """半成品表限长：真收不齐的图会一直留着，不能无限涨。"""
        if len(self._parts) <= limit:
            return
        stale = sorted(self._meta, key=lambda k: self._meta[k][3])[
            : len(self._parts) - limit
        ]
        for key in stale:
            self._parts.pop(key, None)
            self._meta.pop(key, None)

    def sweep(self) -> int:
        """丢掉所有半成品，返回丢掉的传输数。"""
        n = len(self._parts)
        self._parts.clear()
        self._meta.clear()
        return n

    def pending(self) -> int:
        return len(self._parts)

