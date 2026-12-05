"""IPMSG 附件（文件/文件夹）元数据编解码。

条目格式
--------
**5 个位置参数，属性在最后一段**（就是 IPMSG 规范的
``序号:名:大小:修改时间:属性``）：

    条目 = <文件序号>:<文件名>:<大小>:<修改时间>:<文件属性>[:<扩展属性>]:
    多条之间用 \\x07 (\\a) 分隔，**每条后面都跟一个**，含最后一条

.. warning::

   这是**改过一次的结论**。1.4.4 及以前发的是 4 段
   （``序号:名:大小:属性``），靠"属性缺省"侥幸让普通文件能传，
   但**文件夹会被对端当成普通文件**（2026-10-19 用户实测：
   "向原版发桌面的 report 文件夹，显示收到一个文件 report，
   收下来也是个 report 文件"）。根因是属性挪到了第 5 段。

证据链（反汇编的**入栈顺序**，2026-10-19 重新核对）
---------------------------------------------------

``ghidra_report.md`` 的 ``FUN_0085e9c0``（飞秋自己发附件清单的函数）
反编译成 C 时把 64 位参数拆错了，看着像"4 段 + 再追加一段"。直接
用 capstone 反汇编（VA ``0x85ec28``~``0x85ec78``）数入栈才是真相：

.. code-block:: asm

   push [item+0x2c]      ; 第 8 个参数 —— 64 位值的另一半，wsprintfA 用不到
   push [item+0x28]      ; 第 7 个 → 落到**第 4 段**（时间，只打低位 32 bit）
   push [item+0x20]      ; 第 6 个 → 大小低 32 位
   call __allshl         ; sz >> 32 → 大小高 32 位
   push eax              ; 第 5 个 → 大小高 32 位
   push name             ; 第 4 个 → 第 2 段
   push seq              ; 第 3 个 → 第 1 段
   push fmt              ; 第 2 个  ("%d:%s:%x%x:%x:")
   push dst              ; 第 1 个
   call wsprintfA

   ; 之后再追一段：wsprintfA(dst+len, "%x:", [item+0x18])   ← 属性
   ; 最后再追：      wsprintfA(dst+len, "%c", 7)

注意 ``%x%x`` 之间**没有冒号** —— 它是"一段里拼接两个 32 位数"，
所以第一条 wsprintfA 只产出 4 段：``序号:名:大小:时间``，
属性是随后单独追加的**第 5 段**。合计 5 段。

历史实验怎么被误读的（``tools/probe_file_formats.py``）
-------------------------------------------------------

================  ======================================  =========  ===============
候选              条目                                    飞秋弹框    按 5 段读
================  ======================================  =========  ===============
P2                ``0:<名>:1c:1:``                        ✅         属性缺省→REGULAR
P3                ``0:<名>:01c:1:``                       ✅         同上
P6                ``0000:<名>:10000000:1:2=1c:1=0:``      ✅         第5段非数字→REGULAR
P4                ``0:<名>:1c:1:0:``                      ❌         **属性=0 → 无效类型**
P5                ``<序号>:<名>:<属性>:<大小>:<时间>:``     ❌         段序错
================  ======================================  =========  ===============

当时只看到"4 段能过、P4 多一段就挂"，于是选了 4 段。现在看 P4 挂的真正
原因是**它把属性写成了 0**（无效文件类型），不是"多了一段"。P2 能过是因为
**属性缺省时对端按 REGULAR 处理** —— 这正是"文件传得动、文件夹传不动"的
由来：缺省值永远不可能是 DIR。

字段进制：

    | 字段     | 进制     | 说明                                      |
    |----------|----------|-------------------------------------------|
    | 文件序号 | 十进制   | 飞秋用 ``wsprintfA`` 的 ``%d`` 打          |
    | 文件名   | 原样     | 含 ``:`` 时用 ``::`` 转义                  |
    | 大小     | 十六进制 | 飞秋用 ``%x%x`` 打 64 位（高位为 0 时是     |
    |          |          | ``"0" + 不补零的低位``，非 0 时低位补足 8 位）|
    | 修改时间 | 十六进制 | 飞秋传的是 64 位值的低 32 位；我们发 Unix 秒 |
    | 文件属性 | 十六进制 | 低 8 位类型 + 高 24 位扩展属性              |

⚠️ **踩过的坑（2026-10-11，真机联调）**：最初按"扩展属性"思路写成了
``<序号>:<文件名>:02=<大小>,03=<时间>,0d=<属性>,11=<名字>`` ——
把大小/时间/属性塞进了**扩展属性段**，而它们必须是**位置参数**。
结果飞秋收下了整条消息（回了 ``RECVMSG``）却**不弹接收确认框**。

各字段的读法见 ``constants.ATTR_*``。

飞秋/飞鸽工作流中该段出现的命令：
  - ``SENDMSG | FILEATTACHOPT`` 携带附件清单（发送前的协商）
  - ``GETFILEDATA`` 附加段为 ``<packet_no>:<file_id>:<offset>``（**十六进制**）
  - ``GETDIRFILES`` 请求文件夹，附加段同为 ``<packet_no>:<file_id>``
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Iterable, Optional

from .constants import (
    ATTR_ALIASFNAME,
    ATTR_ATIME,
    ATTR_CTIME,
    ATTR_CREATETIME,
    ATTR_MTIME,
    ATTR_PERM,
    ATTR_SIZE,
    ATTR_UNICODEFNAME,
    FILE_ATTR_SEPARATOR,
    FileAttr,
    FileType,
)

#: 附件条目的字段分隔符（HLIST_ENTRY_SEPARATOR）
_NAME_SEP = ":"
#: 旧式「扩展属性」写法里，属性之间用逗号分隔
_ATTR_SEP = ","
#: 我们**发出**的条目字段数：序号 : 文件名 : 大小 : 修改时间 : 属性。
#:
#: **必须 5 段**。少一段（旧版的 4 段）时对端会把"大小"后面的那个数当时间、
#: 属性留空 ⇒ 一律按 REGULAR 处理，于是**文件夹在对端显示成普通文件**
#: （见模块文档"5 个位置参数，属性在最后一段"）。
#: 解码侧 4 段/5 段都认（:meth:`Attachment._decode_positional`），
#: 因为要兼容旧版本自己发的条目。
_OUTBOUND_FIELD_COUNT = 5


@dataclass
class Attachment:
    """一个附件条目。"""

    file_id: int
    name: str
    """显示用的文件名（可能含中文）"""

    size: int = 0
    mtime: int = 0
    file_type: FileType = FileType.REGULAR
    attrs: FileAttr = FileAttr(0)

    #: 传输完成后的本地落盘路径（接收端使用）
    local_path: Optional[str] = None
    #: 目录附件的子文件数量（仅 DIR 有意义）
    child_count: int = 0

    @property
    def is_directory(self) -> bool:
        return self.file_type == FileType.DIR

    @property
    def is_regular(self) -> bool:
        return self.file_type == FileType.REGULAR

    @property
    def file_attr(self) -> int:
        """合并后的 fileattr 字段（低 8 位类型 + 高 24 位扩展属性）"""
        return (int(self.file_type) & 0xFF) | (int(self.attrs) & 0xFFFFFF00)

    def human_size(self) -> str:
        """人类可读的大小。"""
        n = float(self.size)
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if n < 1024 or unit == "TB":
                return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
            n /= 1024
        return f"{n:.1f} TB"

    # ---- 序列化 ----

    def encode(self, encoding: Optional[str] = None) -> str:
        """编码为协议条目字符串（**5 段位置参数式，属性在最后**）。

        :param encoding: 已废弃，仅为兼容旧调用点保留。条目本身是纯文本，
            最终的字节编码由报文层（``Packet.to_bytes``）统一决定 ——
            分两处各自编码会写出"声明 GBK 却混入 UTF-8"的报文。

        产出形如 ``268435456:报告.docx:04f2c:6aa812f9:1:``
        （序号十进制；大小/时间/属性十六进制）；末尾的 ``:`` 与后面的
        ``\\x07`` 都是格式的一部分。

        **属性必须是第 5 段**。它是"这是文件夹还是普通文件"的唯一判据，
        丢了它（发 4 段）对端会按"默认普通文件"处理 —— 这正是 1.4.4
        之前"文件夹传过去变成一个文件"的原因（见模块文档）。
        """
        # 文件名中的 ':' 按规范转义为 '::'
        safe_name = self.name.replace(":", "::")
        return (
            f"{self.file_id:d}:{safe_name}:{_encode_size(self.size)}:"
            f"{self.mtime & 0xFFFFFFFF:x}:{self.file_attr:x}:"
        )

    @classmethod
    def decode(cls, entry: str) -> Optional["Attachment"]:
        """解析单个协议条目。

        兼容三种形态：

        1. **5 段位置参数式**（飞秋发出/接收的标准形态，我们也发这个）——
           ``8a1b:报告.docx:04f2c:6aa812c4:1:``
        2. **4 段位置参数式**（1.4.4 及以前我们自己发的，别家客户端也见过）——
           ``8a1b:报告.docx:04f2c:1:``，属性退到第 4 位
        3. **扩展属性式**（早期本项目写错的兼容分支，收到也别炸）——
           ``8a1b:报告.docx:02=4f2c,03=6531a2c4,0d=1``
        """
        if not entry:
            return None

        # 先切出 文件序号 / 文件名，其余为后续字段
        # 文件名可能包含被转义的 '::'，需按 ':' 从左到右谨慎切分
        fields = _split_respecting_escape(entry, _NAME_SEP, 2)
        if len(fields) < 3:
            return None

        id_text, raw_name, rest = fields[0], fields[1], fields[2]

        # 文件序号：规范用十进制（飞秋的 `%d`）；含 a-f 的按十六进制兜底
        try:
            file_id = int(id_text, 16 if _looks_hex(id_text) else 10)
        except ValueError:
            return None

        name = raw_name.replace("::", ":")
        # 分支判据只用**第 3 段的头一个字段**，不能对整个 rest 判 ``"=" in rest``：
        # 规范形态在第 4 段起也允许出现 ``11=名字`` 这种扩展属性，
        # 那样整串判等号会把位置参数形态误判成旧式键值对形态，
        # 结果 大小/时间 全读成 0（真机上表现为"文件名对了但大小是 0"）。
        first = rest.split(_NAME_SEP, 1)[0]
        if "=" in first:
            return cls._decode_extended(file_id, name, rest)
        return cls._decode_positional(file_id, name, rest)

    @classmethod
    def _decode_positional(
        cls, file_id: int, name: str, rest: str
    ) -> Optional["Attachment"]:
        """位置参数形态。**两种段序都认**，因为两种都真实存在：

        * **5 段（原版飞秋的标准形态，我们也发这个）**
          ``大小:时间:属性[:扩展属性…]``
        * **4 段（1.4.4 及以前本项目的旧形态）** ``大小:属性[:扩展属性…]``
          —— 老版本自己发的条目要能读回来，别的简易客户端也有这么发的。

        判据：看第 3 段（``parts[2]``）存不存在、且**不像扩展属性**。
        扩展属性一定含 ``=``（如 ``11=报告.docx``），时间一定是纯数字，所以

        * ``4f2c:6aa812c4:1:`` → 时间=0x6aa812c4、属性=1
        * ``4f2c:1:``          → 旧形态，属性=1
        * ``4f2c:1:11=名:``    → 属性=1、扩展段 ``11=名``
        """
        parts = rest.split(_NAME_SEP)
        if len(parts) < 2:
            return None

        def _hex(text: str, default: int = 0) -> int:
            try:
                return int(text.strip() or "0", 16)
            except ValueError:
                return default

        size = _hex(parts[0])
        second = parts[1]
        third = parts[2] if len(parts) > 2 else ""

        if third and "=" not in third:
            # 5 段形态（原版标准）
            mtime = _hex(second)
            file_attr = _hex(third, int(FileType.REGULAR))
            extra_from = 3
        else:
            # 4 段旧形态（1.4.4 及以前我们自己发的）
            mtime = 0
            file_attr = _hex(second, int(FileType.REGULAR))
            extra_from = 2

        # 扩展属性段（`:名称=值,值…:`）。规范只允许少量项，
        # 这里尽力而为地捞出 Unicode 文件名，捞不到就用原文件名。
        for extra in parts[extra_from:]:
            unicode_name = _unicode_name_from_extra(extra)
            if unicode_name:
                name = unicode_name
                break

        return cls(
            file_id=file_id,
            name=name,
            size=size,
            mtime=mtime,
            file_type=FileType(file_attr & 0xFF),
            attrs=FileAttr(file_attr & 0xFFFFFF00),
        )

    @classmethod
    def _decode_extended(
        cls, file_id: int, name: str, attr_text: str
    ) -> Optional["Attachment"]:
        """扩展属性形态：``02=大小,03=时间,0d=属性,11=Unicode名``"""
        size = 0
        mtime = 0
        file_attr = int(FileType.REGULAR)
        unicode_name: Optional[str] = None

        for attr in attr_text.split(_ATTR_SEP):
            if "=" not in attr:
                continue
            key_text, _, value = attr.partition("=")
            try:
                key = int(key_text, 16)
            except ValueError:
                continue

            if key == ATTR_SIZE:
                try:
                    size = int(value, 16)
                except ValueError:
                    size = 0
            elif key in (ATTR_MTIME, ATTR_CTIME, ATTR_ATIME, ATTR_CREATETIME):
                if key == ATTR_MTIME:
                    try:
                        mtime = int(value, 16)
                    except ValueError:
                        mtime = 0
            elif key == ATTR_PERM:
                try:
                    file_attr = int(value, 16)
                except ValueError:
                    file_attr = int(FileType.REGULAR)
            elif key in (ATTR_UNICODEFNAME, ATTR_ALIASFNAME):
                if value:
                    unicode_name = value

        if unicode_name:
            name = unicode_name

        return cls(
            file_id=file_id,
            name=name,
            size=size,
            mtime=mtime,
            file_type=FileType(file_attr & 0xFF),
            attrs=FileAttr(file_attr & 0xFFFFFF00),
        )


def _looks_hex(text: str) -> bool:
    """判断一个数字串是否**必须**按十六进制读（含 a-f）。"""
    return any(c in "abcdefABCDEF" for c in text)


def _encode_size(size: int) -> str:
    """按原版 ``wsprintfA("%x%x"/"%x%08x", hi, lo)`` 的写法打 64 位大小。

    飞秋选格式串的条件是"高 32 位是否为 0"：

    * 高 32 位为 0 → ``%x%x``  ⇒ ``"0"`` + **不补零**的低位，如 ``1c`` → ``"01c"``
    * 高位非 0    → ``%x%08x`` ⇒ 高位 + 补足 8 位的低位，如 5 GB → ``"1""40000000"``

    两种写法解析出来是同一个数；这里照抄是为了**逐字节**和原版一致，
    省得下次又为"位数不同"怀疑人生。
    """
    size &= 0xFFFFFFFFFFFFFFFF
    high = size >> 32
    low = size & 0xFFFFFFFF
    return f"{high:x}{low:08x}" if high else f"0{low:x}"


def _unicode_name_from_extra(segment: str) -> Optional[str]:
    """从扩展属性段里捞 Unicode 文件名（``11=名字`` 或裸名字）。

    规范对扩展属性的写法比较含糊（``:附加属性=val1[,val2…]:``），
    各实现不一，所以这里两种都认：
      * ``11=报告.docx``  —— 键值对写法，取等号右边；
      * ``报告.docx``     —— 直接就一个名字。
    只要非空且不像纯数字就当作文件名。
    """
    text = segment.strip()
    if not text:
        return None
    if "=" in text:
        key, _, value = text.partition("=")
        if _looks_hex(key) or key.lower() in ("11", "01"):
            return value or None
        return None
    return text if not _looks_hex(text) else None


def _split_respecting_escape(text: str, sep: str, max_split: int) -> list[str]:
    """按分隔符切分，但把 ``::`` 视为转义的单个冒号。

    仅用于附件条目，不适用于报文头（报文头字段不允许含冒号）。
    """
    out: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(text)
    while i < n and len(out) < max_split:
        ch = text[i]
        if ch == sep:
            if i + 1 < n and text[i + 1] == sep:
                # 转义冒号，原样保留，后续统一还原
                buf.append(sep)
                buf.append(sep)
                i += 2
                continue
            out.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    buf.append(text[i:])
    out.append("".join(buf))
    return out


# --------------------------------------------------------------------------
# 附件清单编解码
# --------------------------------------------------------------------------

def encode_attachments(
    items: Iterable[Attachment], encoding: Optional[str] = None
) -> str:
    """把附件列表编码为附加段中的一个分段。

    **每个**条目后面都跟一个 ``\\x07``，包括最后一条 —— 这是原版飞秋
    ``FUN_0085e9c0`` 的实际行为（循环里无条件 ``wsprintfA(dst, "%c", 7)``），
    照抄它能保证输出与参考实现逐字节一致。多出来的尾部分隔符对
    "先 split 再跳过空段"的解析器（含本模块的 :func:`decode_attachments`）
    是无害的。

    :param encoding: 已废弃，仅兼容旧调用点；字节编码统一由报文层决定。
    """
    entries = [a.encode() for a in items]
    if not entries:
        return ""
    return FILE_ATTR_SEPARATOR.join(entries) + FILE_ATTR_SEPARATOR


def decode_attachments(segment: str) -> list[Attachment]:
    """解析附加段中的附件清单分段。能容忍尾随分隔符与空段。"""
    out: list[Attachment] = []
    if not segment:
        return out
    for entry in segment.split(FILE_ATTR_SEPARATOR):
        entry = entry.strip("\n\r")
        if not entry:
            continue
        att = Attachment.decode(entry)
        if att is not None:
            out.append(att)
    return out


# --------------------------------------------------------------------------
# 从本地文件系统构造附件
# --------------------------------------------------------------------------

#: 文件号分配器，目录递归时保持进程内唯一
_id_lock_seq = iter(range(0x10000000, 0x7FFFFFFF))


def describe_local_path(path: str) -> Attachment:
    """把一个本地文件/目录描述为附件条目。

    目录的情况：协议规定目录条目只描述目录本身，
    其内容由接收端用 ``GETDIRFILES`` 再次请求，形成递归列举。
    """
    st = os.stat(path)
    name = os.path.basename(path.rstrip("/\\")) or path
    is_dir = os.path.isdir(path)

    attrs = FileAttr(0)
    if not (st.st_mode & 0o200):
        attrs |= FileAttr.RONLYOPT
    if name.startswith("."):
        attrs |= FileAttr.HIDDENOPT

    return Attachment(
        file_id=next(_id_lock_seq),
        name=name,
        size=0 if is_dir else st.st_size,
        mtime=int(st.st_mtime),
        file_type=FileType.DIR if is_dir else FileType.REGULAR,
        attrs=attrs,
    )


def walk_directory(path: str, base_id: Optional[int] = None) -> list[Attachment]:
    """递归列举目录内容，生成扁平附件列表。

    协议本身支持目录递归，但不同实现对递归方式支持不一。
    这里在**本地打包**时使用扁平列举，兼容性最好；
    真正的大目录建议先在本地压缩为 zip 再传，减少往返。
    """
    out: list[Attachment] = []
    root = os.path.abspath(path)
    for dirpath, dirnames, filenames in os.walk(root):
        rel = os.path.relpath(dirpath, os.path.dirname(root))
        # 目录自身
        if dirpath != root or True:
            out.append(_describe_rel(os.path.join(root, dirpath), rel))
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            out.append(_describe_rel(full, os.path.join(rel, fn)))
    return out


def _describe_rel(path: str, rel_name: str) -> Attachment:
    st = os.stat(path)
    is_dir = os.path.isdir(path)
    return Attachment(
        file_id=next(_id_lock_seq),
        name=rel_name.replace(os.sep, "/"),
        size=0 if is_dir else st.st_size,
        mtime=int(st.st_mtime),
        file_type=FileType.DIR if is_dir else FileType.REGULAR,
    )


def now_seconds() -> int:
    return int(time.time())
