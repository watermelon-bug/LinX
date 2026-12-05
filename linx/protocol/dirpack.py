"""飞秋"发送文件夹"的数据格式：清单流（打包 / 解包）。

原版飞秋发文件夹时**不逐文件发附件**，整条消息里只有一条
``FileType.DIR`` 附件，其 TCP 数据是一条自描述的"清单流"：

.. code-block:: text

    [0:4]    uint32 LE = 15408      （样本里恒定，语义未定）
    [4:3076] 3072 字节全零
    [3076:]  逐条平铺的条目，每条：::

        <条目总长:4位hex>:<名字:GBK>:<大小:9位hex>:<类型>:14=<mtime hex>:0=16:

**第一段是本条目自身的总字节数**（含第一段与其后的冒号），不是序号也不是
文件号。原版先写占位 ``0000``、整条拼完再回填长度，所以名字长度相同的条目
第一段必然重复（``report.part`` 里 ``0045`` 出现 3 次、``0054`` 出现 6 次）。
对端按它步进解析，写错就整条流失步 —— 见 §2.48。

``类型``：

* ``1`` 普通文件 —— 条目**后面紧跟恰好"大小"个字节的原始内容**
* ``2`` 目录
* ``3`` 返回上级 —— 名字固定为 ``.``，把"当前目录"弹回父目录；这条走
  **另一条格式串**（大小是字面量 ``0``，不是 9 位补零），长度恒为 28=``001c``

整条流是**深度优先**遍历：每个目录先列**本层文件**、再整块下钻子目录，
末尾跟一条 ``.`` 回到上一级（§2.55 用原版一手样本定案；以前写成"子目录在
前"，虽然能解析成同一棵树，但对端是手写状态机，顺序不对就提前收尾）。
"大小"字段是 ``%x%08x``（高 32 位 + 低 32 位补零）拼出来的普通十六
进制数，直接 ``int(x, 16)`` 即可。

开头那 3076 字节头部**不是必然存在**的：原版对"2 段式请求"
（``<报文号>:<文件号>``）回的是裸条目（§2.58）。解包侧有兜底，
打包侧由 :func:`iter_stream` 的 ``with_header`` 参数控制。

证据
----
``dist_v49/FeiQ-Py/report.part``（原版发来的 130893077 字节真实样本）逐字节走
通：31 条条目 = 27 文件 + 2 目录 + 2 条"返回上级"，末尾精确对齐，文件内容
合计 130887983 恰好等于附件里声明的大小（``130893077 - 130887983 = 5094 =
3076 头 + 2018 个条目头``）。

⚠️ 附件的 ``size`` 只算**文件内容之和**，不含这些头 —— 所以接收目录时
**不能**用它做长度校验（本模块的 :func:`unpack_dir_stream` 读到流尾为止）。

编码固定用 GBK（与原版一致）；不跟随对端的 UTF-8 能力位 —— 收发两端都用
同一规则，才不会出现"清单能解析、文件名是乱码"。
"""

from __future__ import annotations

import os
import re
import struct
from dataclasses import dataclass, field
from typing import BinaryIO, Callable, Iterator, Optional, Sequence

__all__ = [
    "DIR_BLOCK_TAG",
    "DIR_HEADER_SIZE",
    "StreamEntry",
    "UnpackResult",
    "build_stream",
    "declared_size",
    "iter_stream",
    "looks_like_dir_stream",
    "scan_dir",
    "stream_size",
    "unpack_dir_stream",
]

#: 清单流开头 4 字节的取值。样本里恒为 ``15408``（0x3C30）。
#: 语义未定（不像长度、不像校验和），按原样复刻；对端若拒收先怀疑这里。
DIR_BLOCK_TAG = 15408

#: 紧跟其后的保留区长度（实测全零）。
DIR_BLOCK_RESERVED = 3072

#: 清单流头部总长。
DIR_HEADER_SIZE = 4 + DIR_BLOCK_RESERVED

#: 条目类型：普通文件 / 目录 / 返回上级。
TYPE_FILE = 1
TYPE_DIR = 2
TYPE_UP = 3

#: 条目里那两个 ``键=值`` 字段。样本里恒为 ``14=<mtime>`` 与 ``0=16``。
_KEY_MTIME = "14"
_KEY_TAIL = "0"
_VAL_TAIL = "16"

#: "返回上级" 条目的长度（样本里恒为 ``001c``）。这个值是**算出来的**：
#: ``.:0:3:14=<8位>:0=16:`` 共 23 字节，加 ``001c:`` 这 5 字节正好 28。
#: 这里只留作断言锚点 —— 别再把它当成"文件号"往流里写（1.4.5 的错）。
_UP_ENTRY_LEN = 0x1C

#: 条目头的正则。六段用 ``:`` 隔开，最后两段形如 ``键=值`` —— 这个形状足够
#: 独特，可以用来在任意位置"认出"一条条目（头部长度未知时靠它兜底定位）。
_ENTRY_RE = re.compile(
    rb"(?P<id>[0-9a-fA-F]{1,8})"
    rb":(?P<name>[^:]{0,255})"
    rb":(?P<size>[0-9a-fA-F]{1,16})"
    rb":(?P<type>[0-9a-fA-F]{1,2})"
    rb":(?P<mtime>[0-9a-fA-F]{1,8}=[0-9a-fA-F]{1,8})"
    rb":(?P<attr>[0-9a-fA-F]{1,8}=[0-9a-fA-F]{1,8}):"
)

#: 名字里不允许出现的字符（跨平台合并 Windows 的限制）。
_BAD_NAME_CHARS = '<>:"/\\|?*'


@dataclass
class StreamEntry:
    """清单流里的一条条目。"""

    name: str  #: 写进流里的名字（不含路径）
    file_type: int  #: TYPE_FILE / TYPE_DIR / TYPE_UP
    size: int = 0  #: 文件字节数；目录与"返回上级"为 0
    mtime: int = 0
    path: str = ""  #: 本地绝对路径（仅打包时有意义）

    def encode(self) -> bytes:
        """把这条条目编码成流里的字节（**不含**文件内容）。

        第一段是**本条目自身的总字节数**（4 位 hex，含第一段及其后的冒号），
        不是序号、也不是文件号 —— 证据是 ``report.part`` 里 29 条条目全部
        自洽（``0029``=41 字节、``002a``=42、``0045``×3 都是 69、``001c``=28），
        而且名字长度相同的条目第一段必然重复。原版的做法是先写占位 ``0000``，
        整条拼完再用 ``%04x`` 把长度回填进前 4 个字符（这正好解释了反汇编里
        ``wsprintfA`` 之后又调了一次 ``wsprintfA``）。

        对端是**按这个长度步进解析**的：写成递增序号（1.4.5 及以前）会让它
        从第 2 个字节起就错位，表现成"文件传送错误 / 共 0 个文件"。
        """
        if self.file_type == TYPE_UP:
            # "返回上级"是**另一条格式串**：大小字段是字面量 ``0``（不是 9 位
            # 补零）。长度算出来恒为 28 = ``001c``，与样本完全一致。
            body = (
                f".:0:{TYPE_UP:x}:"
                f"{_KEY_MTIME}={self.mtime & 0xFFFFFFFF:08x}:"
                f"{_KEY_TAIL}={_VAL_TAIL}:"
            ).encode("ascii")
        else:
            name = _encode_name(self.name)
            # 大小字段是原版 ``%x%08x``（高 32 位 + 低 32 位补零）拼出来的，
            # 也就是"至少 9 位十六进制"；直接按十六进制读回即可。
            body = (
                name
                + f":{self.size:09x}".encode("ascii")
                + f":{self.file_type:x}:".encode("ascii")
                + f"{_KEY_MTIME}={self.mtime & 0xFFFFFFFF:08x}".encode("ascii")
                + f":{_KEY_TAIL}={_VAL_TAIL}:".encode("ascii")
            )
        return f"{4 + 1 + len(body):04x}:".encode("ascii") + body


@dataclass
class UnpackResult:
    """解包结果。"""

    files: int = 0
    dirs: int = 0
    bytes: int = 0  #: 实际消费掉的清单流字节数（含头部与条目头）
    names: list[str] = field(default_factory=list)  #: 落盘的相对路径（调试用）


# --------------------------------------------------------------------------
# 打包
# --------------------------------------------------------------------------


def _encode_name(name: str) -> bytes:
    """名字按 GBK 编码（与原版一致）。编不出的字符退化成 ``?``。"""
    try:
        return name.encode("gbk")
    except UnicodeEncodeError:
        return name.encode("gbk", "replace")


def scan_dir(root: str) -> list[StreamEntry]:
    """深度优先列举目录，生成清单流条目（含开头那条"根目录本身"）。

    ★ 顺序必须与原版一致（§2.55 一手样本 `hostdir111.stream` 定的案）：
    **先本层文件、再子目录整块、末尾一条"返回上级"**。

    这个顺序以前写反了（子目录在前）。单独看两条流都"能解析成同一棵树"，
    但对端是**手写解析器**（`feiq.exe` 里没有 scanf 格式串），它按顺序
    推进状态机 —— 先给子目录会让它提前收尾，所以不能"反正树一样"。
    回放原版自己的字节也曾失败，说明顺序**不是**唯一原因，但没有任何理由
    继续和原版不一致。

    符号链接不跟随（避免环），不可读的条目跳过。
    """
    root = os.path.abspath(root)
    out: list[StreamEntry] = []
    _scan_into(root, os.path.basename(root.rstrip("\\/")) or root, out, set())
    return out


def _scan_into(
    dirpath: str, name: str, out: list[StreamEntry], seen: set[str]
) -> None:
    real = os.path.realpath(dirpath)
    if real in seen:  # 目录环（Windows 的 junction / Linux 的 bind mount）
        return
    seen.add(real)

    mtime = _safe_mtime(dirpath)
    out.append(StreamEntry(name=name, file_type=TYPE_DIR, mtime=mtime, path=dirpath))

    try:
        with os.scandir(dirpath) as it:
            items = sorted(it, key=lambda e: e.name.lower())
    except OSError:
        items = []

    subdirs = [e for e in items if _is_dir(e)]
    files = [e for e in items if _is_file(e)]

    # ★ 文件在前、子目录在后 —— 逐字节对齐原版（§2.55）。
    for entry in files:
        try:
            size = entry.stat().st_size
        except OSError:
            continue
        out.append(
            StreamEntry(
                name=entry.name,
                file_type=TYPE_FILE,
                size=size,
                mtime=_safe_mtime(entry.path),
                path=entry.path,
            )
        )

    for entry in subdirs:
        _scan_into(entry.path, entry.name, out, seen)

    out.append(StreamEntry(name=".", file_type=TYPE_UP, mtime=mtime, path=dirpath))


def _is_dir(entry: "os.DirEntry[str]") -> bool:
    try:
        return entry.is_dir(follow_symlinks=False)
    except OSError:
        return False


def _is_file(entry: "os.DirEntry[str]") -> bool:
    try:
        return entry.is_file(follow_symlinks=False)
    except OSError:
        return False


def _safe_mtime(path: str) -> int:
    try:
        return int(os.stat(path).st_mtime)
    except OSError:
        return 0


def header_bytes() -> bytes:
    """清单流头部：4 字节标记 + 3072 字节零。"""
    return struct.pack("<I", DIR_BLOCK_TAG) + b"\x00" * DIR_BLOCK_RESERVED


def stream_size(entries: Sequence[StreamEntry], *, with_header: bool = True) -> int:
    """整条流的字节数（头部 + 全部条目头 + 全部文件内容）。"""
    total = DIR_HEADER_SIZE if with_header else 0
    for art in entries:
        total += len(art.encode())
        if art.file_type == TYPE_FILE:
            total += art.size
    return total


def declared_size(entries: Sequence[StreamEntry]) -> int:
    """附件里该声明的大小 —— **只算文件内容之和**（与原版一致）。

    原版就是这么干的（``report`` 那条附件写 130887983，实际发 130893077），
    所以接收端不能拿它做长度校验。
    """
    return sum(art.size for art in entries if art.file_type == TYPE_FILE)


def iter_stream(
    entries: Sequence[StreamEntry],
    chunk_size: int = 64 * 1024,
    *,
    with_header: bool = True,
) -> Iterator[bytes]:
    """按清单流格式产出字节块（头部 → 条目 → 文件内容……）。

    :param with_header: **原版对两种请求回两种形状**（§2.58 一手抓包）：

        * 请求附加段是 ``<报文号>:<文件号>``（2 段，原版接收端就这么发）
          ⇒ 回**裸条目**，一个字节的头部都没有（实测 243 字节：
          ``0027:zzq6:…`` / ``0028:a.txt:…`` / ``001c:.:…``）；
        * 请求附加段带第 3 段偏移（我们自己的接收端这么发）⇒ 回**带头部的
          整条流**（这也是原版对我们发的——原版 → 我们 那条方向 3326 字节的
          首片正好 3076 字节的头部）。

        少给头部时用 ``False``。别把这个开关当成"可选的优化"，它是对端
        解析器的输入前提。
    """
    if with_header:
        yield header_bytes()
    for art in entries:
        yield art.encode()
        if art.file_type != TYPE_FILE:
            continue
        try:
            with open(art.path, "rb") as fh:
                while True:
                    chunk = fh.read(chunk_size)
                    if not chunk:
                        break
                    yield chunk
        except OSError:
            # 文件在列举后被删 / 无权限：内容少一段，对端会看到 0 字节文件。
            # 不能在这里抛 —— 整条流已经发出去了，抛了只会把连接搞成半截。
            continue


def build_stream(root: str, *, with_header: bool = True) -> bytes:
    """把整个目录打成一条清单流（测试与小目录用；大目录请走 :func:`iter_stream`）。"""
    return b"".join(iter_stream(scan_dir(root), with_header=with_header))


# --------------------------------------------------------------------------
# 解包
# --------------------------------------------------------------------------


class _Reader:
    """带预读缓冲的顺序读取器：既能"看一眼"条目头，也能把 N 字节抄进文件。"""

    def __init__(self, fh: BinaryIO) -> None:
        self._fh = fh
        self._buf = bytearray()
        self._pos = 0
        self.pos = 0  #: 已消费的绝对偏移

    def _fill(self, want: int) -> None:
        if len(self._buf) - self._pos >= want:
            return
        if self._pos:
            del self._buf[: self._pos]
            self._pos = 0
        while len(self._buf) < want:
            chunk = self._fh.read(max(65536, want - len(self._buf)))
            if not chunk:
                break
            self._buf += chunk

    def peek(self, count: int) -> bytes:
        self._fill(count)
        return bytes(self._buf[self._pos : self._pos + count])

    def skip(self, count: int) -> None:
        self._fill(count)
        self._pos += count
        self.pos += count

    def match_entry(self):
        """在当前偏移尝试匹配一条条目头；成功时**不**消费。"""
        size = 512
        while True:
            head = self.peek(size)
            match = _ENTRY_RE.match(head)
            if match is not None:
                return match
            if len(head) < size or size >= 8192:
                return None
            size *= 2

    def copy_to(self, count: int, target: str) -> int:
        """把接下来 ``count`` 字节写进 ``target``，返回实际写入的字节数。"""
        written = 0
        with open(target, "wb") as out:
            while written < count:
                if self._pos >= len(self._buf):
                    self._fill(1)
                    if self._pos >= len(self._buf):
                        break
                avail = len(self._buf) - self._pos
                take = min(avail, count - written)
                out.write(self._buf[self._pos : self._pos + take])
                self._pos += take
                self.pos += take
                written += take
        return written


def looks_like_dir_stream(path: str) -> bool:
    """这个文件是不是飞秋的目录清单流（按头部嗅探，不动文件）。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(DIR_HEADER_SIZE)
    except OSError:
        return False
    if len(head) < DIR_HEADER_SIZE:
        return False
    if struct.unpack("<I", head[:4])[0] != DIR_BLOCK_TAG:
        return False
    return not any(head[4:DIR_HEADER_SIZE])


def _locate_first_entry(reader: _Reader) -> int:
    """跳过头部，把读位置放到第一条条目上。

    正常情况是固定的 3076 字节；头部长度若与原版不同，就在前 64KB 里找第一
    条形如 ``<hex>:<名字>:<hex>:<类型>:<键=值>:<键=值>:`` 的条目 —— 这个形状
    不会在文件内容里偶然出现（要求两段 ``键=值``），足够可靠。
    """
    head = reader.peek(DIR_HEADER_SIZE)
    if len(head) >= DIR_HEADER_SIZE and struct.unpack("<I", head[:4])[0] == DIR_BLOCK_TAG:
        if not any(head[4:DIR_HEADER_SIZE]):
            reader.skip(DIR_HEADER_SIZE)
            return DIR_HEADER_SIZE
    window = reader.peek(65536)
    for start in range(len(window)):
        if _ENTRY_RE.match(window, start) is not None:
            reader.skip(start)
            return start
    raise ValueError("不是目录清单流（找不到任何条目）")


def _safe_name(name: str) -> str:
    """把流里的名字洗成安全的本地文件名（不许带路径、不许是 . / ..）。"""
    cleaned = "".join("_" if ch in _BAD_NAME_CHARS else ch for ch in name)
    cleaned = cleaned.strip().replace("\x00", "")
    if cleaned in ("", ".", ".."):
        return "_"
    return cleaned


def _unique_target(path: str) -> str:
    """同名已存在时加 ``(2)、(3)`` —— 绝不覆盖用户已有文件。"""
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    for index in range(2, 10000):
        candidate = f"{stem}({index}){ext}"
        if not os.path.exists(candidate):
            return candidate
    return f"{stem}({os.getpid()}){ext}"


def unpack_dir_stream(
    source: str,
    dest_dir: str,
    *,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> UnpackResult:
    """把清单流解包到 ``dest_dir``。

    :param source: 清单流文件路径（接收时就是那个 ``.part``）
    :param dest_dir: 目标目录。流里第一条目录条目描述的就是它自己，
        不会再往下套一层。
    :raises ValueError: 文件根本不是清单流
    :raises OSError: 文件内容比条目里声明的短（截断）
    """
    os.makedirs(dest_dir, exist_ok=True)
    total = os.path.getsize(source)
    result = UnpackResult()

    with open(source, "rb") as fh:
        reader = _Reader(fh)
        _locate_first_entry(reader)

        cur = dest_dir
        stack: list[str] = []
        root_seen = False

        while True:
            match = reader.match_entry()
            if match is None:
                break

            name = _safe_name(match.group("name").decode("gbk", "replace"))
            file_type = int(match.group("type"), 16)

            if file_type == TYPE_FILE:
                size = int(match.group("size"), 16)
                reader.skip(match.end())
                target = _unique_target(os.path.join(cur, name))
                copied = reader.copy_to(size, target)
                if copied != size:
                    raise OSError(
                        f"目录流被截断：{name} 应有 {size} 字节，只读到 {copied} 字节"
                    )
                result.files += 1
                result.names.append(os.path.relpath(target, dest_dir))
            elif file_type == TYPE_DIR:
                reader.skip(match.end())
                if root_seen:
                    stack.append(cur)
                    cur = os.path.join(cur, name)
                    os.makedirs(cur, exist_ok=True)
                    result.dirs += 1
                else:
                    # 第一条目录条目 = 这条附件本身的目录，落在 dest_dir 里
                    root_seen = True
                    stack.append(cur)
            elif file_type == TYPE_UP:
                reader.skip(match.end())
                if stack:
                    cur = stack.pop()
            else:
                # 未知类型：条目头后面跟多少内容无从得知，只能停在这里。
                reader.skip(match.end())
                break

            result.bytes = reader.pos
            if on_progress is not None:
                on_progress(result.bytes, total)

    return result
