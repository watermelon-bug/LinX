"""原版飞秋的「文件共享」载荷（§2.84）—— 条目串与错误串的编解码。

**这些命令不是我们发明的**，是 `feiq.exe` 真实在用的，所以能和原版互通：

    0x94 请求公开列表  →  0x95 应答
    0x90 请求列表      →  0x91 应答
    0x92 提交共享密码  →  0x91 应答（成功给条目；失败给 `Error:…`）

条目串是 ``::`` 分隔的 6 段、整个报文末尾带一个 ``\\x00``::

    序号::名称::类型::大小::修改时间::下载次数

★ **一个报文里可以有任意多条**，条目之间用 ``||`` 隔开。这一点 1.6.3 才实测到：
共享目录里有两个东西时，原版把它们**塞进同一个 0x95**，而不是发两个报文::

    0::software::0::275336091::2026-10-23 23:41:16::2||1::a.txt::1::12::2026-10-20 22:28:18::2\\x00

只按 ``::`` 切的话，两条会被粘成一条：名称变成
``software::0::275336091::2026-10-23 23:41:16::2||1::a.txt``、
大小取到第二个文件的大小 —— 界面上就只剩一行"software"，``a.txt`` 看不见了。
（我们**发**的时候一条一个报文，原版照样吃得下，实测能下载能进目录，所以不改发送侧。）

**为什么单独一个模块**：这条格式有三处"看着像但不对"的地方 ——
① 段分隔符是**两个**冒号（不是 IPMSG 那种一个），所以不能用 ``split(":")``；
② 名称里万一出现 ``::`` 就会切错段，只能**从右往左**取后 5 段、剩下的全算名字；
③ 多条之间是 ``||``，不是换行也不是 NUL（NUL 只在整包末尾，见上）。
三点都写进 :func:`decode_entry` / :func:`decode_answers` 里了。
"""

from __future__ import annotations

import math
import time
from typing import Any, Optional

#: 段分隔符（**两个**冒号，与 IPMSG 的单冒号不同）
SEP = "::"

#: 条目之间的分隔符（**两个竖线**）。
#: ★ 实测（2026-10-27）：原版把**所有条目塞进同一个报文**，条目之间就是这个。
#: 别拿 NUL 当分隔 —— 整包末尾才有一个 NUL，中间那些条目彼此是紧挨着的。
ENTRY_SEP = "||"

#: 一个应答报文里最多装多少字节的条目串（GBK 字节）。
#: 报文硬上限是 ``MAX_PACKET_BYTES``（60 KB），这里留一半余量 —— 头像/
#: 能力位那些段也占地方，真顶到 60 KB 会被发送侧直接拒掉（抛 ValueError）。
#: 超了就按 :func:`encode_answers` 切成几个报文（下策，见那个函数的注释）。
MAX_ANSWER_BYTES = 32 * 1024

#: 条目固定段数：序号 名称 类型 大小 修改时间 下载次数
FIELD_COUNT = 6

#: "我有共享，但一项都没有"的应答载荷 —— 只有一个结尾 NUL。#:
#: ★ 连这条都不回，对端是**等应答超时**，界面弹的是
#: ``请求共享文件信息失败！可能用户已下线,或网络原因!`` —— 用户 2026-10-27
#: 实测报的就是这个。所以"没共享"必须回一条**空清单**，不是"不回"（§2.85 ⑬）。
EMPTY_ANSWER = "\x00"

#: 错误载荷的前缀
ERROR_PREFIX = "Error:"

#: 已知错误码（原版界面按它分流，见 README §2.84）。
#:
#: ★ 2026-10-27 反汇编确认：这五个是原版 ``feiq.exe`` 里**全部的**密码相关
#: 错误串（.rdata 0xE8A32C~0xE8A468，ANSI 与 UTF-16 各一份），都是
#: ``0x91`` 应答的**整条载荷**，形如 ``Error:XXX!``（前缀 + 感叹号）。
#: 别自己编新的，对端不认。
ERR_INPUT_PASSWORD = "Input Password"
ERR_PASSWORD_WRONG = "Password not correct"
ERR_PASSWORD_TIP = "Password Tip"
ERR_NEED_PASSWORD = "Need Password"
ERR_PASSWORD_TOO_MUCH = "Password try too much"

#: 原版密码失败限流：**600 秒内超过 10 次**就回 `Error:Password try too much!`。
#: 反汇编地址 0x6FC4BA（``mov [ebp-0x85ec], 0x927c0`` = 600000 ms）与
#: 0x6FC4C4（``mov [ebp-0x85e8], 0xa`` = 10）。计数是**收到 0x92 就 +1**，
#: 与这次对不对无关 —— 所以第 11 次即使输对了也会被挡。
PWD_WINDOW_SEC = 600
PWD_MAX_TRIES = 10

#: ★ 密码在线上是**加扰**的：每个字节与 ``0x7F`` 异或（1.7.5 实测，§2.86 ⑲）。
#:
#: 定案证据（两次独立样本、四个字节全中）：
#:
#: =================  ==================  ==========================
#: 用户输入            线上收到的字节       计算
#: =================  ==================  ==========================
#: ``"22"``           ``4d 4d``（"MM"）    ``0x32 ^ 0x7F = 0x4D``
#: ``"  "``（空格×2）   ``5f 5f``（"__"）    ``0x20 ^ 0x7F = 0x5F``
#: =================  ==================  ==========================
#:
#: 第二个样本是"我们当共享方、原版来输密码"时从**我们自己的日志**里读到的
#: （第 1.7.4 版一直用明文发/比，所以那条一直失败，用户也就一直被告知
#: "密码不正确"）。ASCII 口令加扰后仍是 ASCII（``0x20~0x7E`` → ``0x01~0x5F``），
#: 所以抓包/日志里能直接看出可打印字符 —— ``__`` 就是这么被误认成"两个空格"的。
PWD_MASK = 0x7F

#: 共享密码输入框的**字符**上限（1.7.6）。
#:
#: ★ 先说结论：**原版没有任何上限**。举证（对 ``D:/soft/feiq.exe`` 3.0.0.1）：
#:
#:   * 138 个 ``RT_DIALOG`` 里，四个密码框全是**标准 ``Edit`` 控件**
#:     （``#273 输入密码`` 的 id=1078、``#271 文件共享密码`` 的 id=1079/1080/1149，
#:     样式都带 ``ES_PASSWORD|ES_AUTOHSCROLL``）—— 也就是说它们**能吃**
#:     ``EM_SETLIMITTEXT``；
#:   * 但全程序 ``EM_SETLIMITTEXT``（``0x00C5``）只有两处封装
#:     （``0x189a90`` / ``0x18c4a0``，都是"取 [obj+0x20] 当 hwnd，再 push 长度"的
#:     setter），既**没有一处直接 ``call``**，这两个地址也**从未作为常量出现在任何节**
#:     （不在 vtable、不在数据表）⇒ 是死代码。
#:   ⇒ 密码框走 Windows 单行 EDIT 的默认上限 ``0x7FFFFFFE``，等于"不限"。
#:   查法见 ``tools/dump_dialogs.py``（列对话框控件）与 ``tools/find_edit_limit.py``。
#:
#: 所以 256 是**我们自己定的工程上限**，不是抄来的数字。取它的理由：
#:
#:   ① 密码要进 UDP 报文（``0x92`` 的附加段），GBK 最多 2 字节/字 ⇒ 256 字 = 512 字节，
#:      加扰后同样 512 字节，整包 < 700 字节，离 IP 分片还远；
#:   ② 任何真实口令都远小于它（256 已经超过多数系统的"用户名+密码"总长）；
#:   ③ 再往上几乎必然是"把一整段文字粘进了密码框"，截住比放过去好。
#:
#: ★ 只用在**输入框**（``QLineEdit.setMaxLength``）。协议层收发一律按实际字节处理、
#: **不截断** —— 对端真发来 300 字的密码我们也照比，免得平白把能进的人挡在门外。
PWD_MAX_CHARS = 256


def mask_password(text: str) -> bytes:
    """把明文密码变成**线上字节**：GBK 编码 → 逐字节 ``^0x7F`` → 末尾补 ``\\x00``。

    ★ 必须返回**字节**而不是 str：加扰后可能不是合法 GBK（中文字符尤甚），
    走 :class:`linx.protocol.packet.Packet` 的 ``extra``（先解码成 str 再编回去）
    会把字节改坏，必须用 ``_wire_with_raw_extra()`` 原样拼上去。
    """
    raw = (text or "").encode("gbk", errors="replace")
    return bytes(b ^ PWD_MASK for b in raw) + b"\x00"


def unmask_password(raw: bytes) -> str:
    """把收到的附加段字节解回明文密码。

    **按 ``\\x00`` 分段逐段解扰**，再把段落用 ``\\x00`` 拼回去 —— 不能只解第一段：
    有的客户端正文空着、把密码放在第二段（实测过），只解第一段就把密码丢了。
    每段解不出来时退回 latin-1，保证任何字节流都能变成字符串、不抛异常
    （加扰后常常不是合法 GBK，中文口令尤甚）。
    """
    out = []
    for seg in bytes(raw or b"").split(b"\x00"):
        if not seg:
            out.append("")
            continue
        plain = bytes(b ^ PWD_MASK for b in seg)
        try:
            out.append(plain.decode("gbk"))
        except UnicodeDecodeError:
            out.append(plain.decode("latin-1"))
    return "\x00".join(out).rstrip("\x00")

#: 时间格式（原版就是 ``%Y-%m-%d %H:%M:%S``，不带时区）
TIME_FMT = "%Y-%m-%d %H:%M:%S"
#: 类型段的取值。**实测只有 "0" 这一个样本**（对端共享的是目录），
#: 所以判据写成"0 = 目录、其余都当文件"，宁可把未知类型当文件也不要
#: 把文件当目录（后者会让我们去发起一次目录传输，必失败）。
TYPE_DIR = "0"
TYPE_FILE = "1"


# --------------------------------------------------------------------------
# 时间
# --------------------------------------------------------------------------

def format_time(epoch: float) -> str:
    """本地时间 → ``2026-10-23 23:41:16``。"""
    return time.strftime(TIME_FMT, time.localtime(epoch or time.time()))


def parse_time(text: str) -> float:
    """``2026-10-23 23:41:16`` → epoch；解析不了给 0（界面显示成空白，不抛异常）。"""
    try:
        return time.mktime(time.strptime((text or "").strip(), TIME_FMT))
    except (ValueError, OverflowError):
        return 0.0


# --------------------------------------------------------------------------
# 条目
# --------------------------------------------------------------------------

def encode_entry(entry: dict, index: int = 0) -> str:
    """一条共享条目 → 原版格式的字符串（不含末尾 NUL，发包时由调用方补）。

    :param entry: 用本项目统一的键：``name`` / ``size`` / ``mtime`` / ``dir``，
                 可选 ``downloads``（原版界面有「下载次数」列）。
    """
    name = str(entry.get("name", ""))
    # 名称里出现分隔符会把段数搞乱，对端按"从右取 5 段"解析 —— 那样它会把
    # 我们名字的后半截当名字。这里把连续冒号压成一个，宁可名字略有出入。
    name = name.replace(SEP, ":")
    is_dir = bool(entry.get("dir"))
    return SEP.join(
        (
            str(int(entry.get("index", index) or 0)),
            name,
            TYPE_DIR if is_dir else TYPE_FILE,
            str(int(entry.get("size") or 0)),
            format_time(float(entry.get("mtime") or 0)),
            str(int(entry.get("downloads") or 0)),
        )
    )


def decode_entry(text: str) -> Optional[dict]:
    """原版格式的一行 → 本项目统一的条目 dict；不像条目就返回 ``None``。

    解析方向是**从右往左**：名称里允许出现 ``::``（虽然原版不会这么发，
    但别的实现可能会），所以右数 5 段是固定字段、左边剩下的全部拼回名称。
    """
    # 末尾的 ``\x00`` 是整包的终止符；两侧偶发的 ``|`` 是条目分隔符的残留
    # （名称里不可能有 ``|``，Windows 不允许这个字符，剥掉是安全的）
    raw = (text or "").strip("\x00|").strip()
    if not raw or raw.startswith(ERROR_PREFIX):
        return None
    parts = raw.split(SEP)
    if len(parts) < FIELD_COUNT:
        return None
    # 序号永远是第 1 段；名称从第 2 段到倒数第 4 段（名字里若含分隔符，
    # 会被原样拼回去）；最后 4 段固定是 类型/大小/时间/下载次数。
    name = SEP.join(parts[1:-4])
    type_text, size_text, mtime_text, downloads_text = parts[-4:]
    if not name:
        return None
    try:
        index = int(parts[0])
    except ValueError:
        index = 0
    try:
        size = int(size_text)
    except ValueError:
        size = 0
    try:
        downloads = int(downloads_text)
    except ValueError:
        downloads = 0
    return {
        "name": name,
        "dir": type_text.strip() == TYPE_DIR,
        "size": size,
        "mtime": parse_time(mtime_text),
        "downloads": downloads,
        "index": index,
    }


def encode_answers(entries: list[dict], max_bytes: int = 0) -> list[str]:
    """一批条目 → 一个（或几个）**合并载荷**，条目之间 ``ENTRY_SEP``。

    ★★ 1.9.2（§2.138）：**必须合并，不能一条一个报文**。

    1.6.3 就实测到"原版把所有条目塞进同一个报文、用 ``||`` 隔开"，但当时
    我们自己的实现选了"一条一个报文"，理由是"原版两种都认"——那个结论是在
    **根清单只有 1 条**的情况下得出的，等于没验证。1.9.1 用户实测把真相
    逼出来了：原版双击进我们的共享目录，159 条只显示出**最后一条**
    （``随心搜``，正是我们发的第 159 个报文）。原因就是原版把**每一个**
    ``0x99`` 报文当成"这个目录的完整清单"——一条一个报文等于把清单
    覆盖了 159 次，最后只剩最后一条。

    反汇编旁证（§2.138）：``0x99`` 的处理器走 ``0x9A8480``，那个函数里
    ``Find(L"||")`` 命中后走"拆多条"分支、没命中走"单条"分支 —— 合并载荷
    才是它设计上的形状。

    :param max_bytes: 单个载荷的字节上限（0 = 用 :data:`MAX_ANSWER_BYTES`）。
        超了就切成几个报文 —— 这是**下策**（每个报文都会覆盖一次），
        只在条目多到一包放不下时才会发生。
    :return: 载荷列表；``entries`` 为空时返回 ``[""]``（= 空清单）。
    """
    limit = max_bytes or MAX_ANSWER_BYTES
    payloads: list[str] = []
    current: list[str] = []
    size = 0
    for index, entry in enumerate(entries or []):
        text = encode_entry(entry, index)
        # 按 GBK 算字节数（线上就是 GBK）：中文名 1 字 = 2 字节，
        # 拿 ``len(str)`` 会低估一半，切包就会切到线上超长。
        cost = len(text.encode("gbk", "replace")) + len(ENTRY_SEP)
        if current and size + cost > limit:
            payloads.append(ENTRY_SEP.join(current))
            current, size = [], 0
        current.append(text)
        size += cost
    if current or not payloads:
        payloads.append(ENTRY_SEP.join(current))
    return payloads


def decode_answers(payload: str) -> tuple[list[dict], str]:
    """一个应答载荷 → ``(条目列表, 错误码)``。

    * 正常：**一个报文里可能有多条**，条目之间是 ``||``（实测，见模块文档）。
      所以这里按 ``||`` 先拆；再顺手兼容 NUL / 换行分隔的实现 —— 多拆一层不会
      把正常数据拆坏（文件名里不可能有 ``|``，Windows 不允许）。
    * 错误：载荷以 ``Error:`` 开头，返回 ``([], 错误码)``，条目为空。
    """
    text = (payload or "").strip("\x00")
    if not text:
        return [], ""
    if text.lstrip().startswith(ERROR_PREFIX):
        return [], parse_error(text)

    entries: list[dict] = []
    for chunk in text.replace("\r", "").split("\n"):
        for piece in chunk.split("\x00"):
            for item in piece.split(ENTRY_SEP):
                entry = decode_entry(item)
                if entry is not None:
                    entries.append(entry)
    return entries, ""


def parse_error(payload: str) -> str:
    """``Error:Password not correct!`` → ``"Password not correct"``（不含 `!`）。"""
    text = (payload or "").strip("\x00 \t\r\n")
    if text.startswith(ERROR_PREFIX):
        text = text[len(ERROR_PREFIX):]
    return text.rstrip("!").strip()


def error_message(code: str) -> str:
    """错误码 → 给用户看的中文（照原版那几句的意思写，不逐字抄）。"""
    code = (code or "").strip()
    if not code:
        return ""
    if code.startswith(ERR_INPUT_PASSWORD):
        return "对方设置了共享密码，请输入密码后再查看"
    if code.startswith(ERR_PASSWORD_WRONG):
        return "共享密码不正确"
    if code.startswith(ERR_PASSWORD_TIP):
        return "对方设置了密码提示"
    if code.startswith(ERR_PASSWORD_TOO_MUCH):
        return "密码错误次数太多，请过 10 分钟再试"
    if code.startswith(ERR_NEED_PASSWORD):
        return "对方要求先输入共享密码"
    return f"对方返回错误：{code}"


def needs_password(code: str) -> bool:
    """这个错误是不是"缺密码"（界面据此决定要不要把密码框亮出来）。"""
    return (code or "").strip().startswith(ERR_INPUT_PASSWORD)


def encode_error(code: str) -> str:
    """错误码 → 原版能认的错误载荷（带 ``Error:`` 前缀和感叹号）。"""
    return f"{ERROR_PREFIX}{(code or '').strip()}!"


def human_size(size: Any) -> str:
    """字节数 → ``262.5 MB``（和原版那一列的写法一致：一位小数 + 空格）。
    ★ **截断，不四舍五入**：实测样本 ``275331439`` 字节 = 262.5627… MB，
    原版界面上写的是 ``262.5 MB``。四舍五入会得到 ``262.6``，与截图对不上 ——
    这种一位小数的差异最容易被当成"我们算错了"。
    """
    try:
        value = float(size or 0)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{math.floor(value * 10) / 10:.1f} {unit}"
        value /= 1024
    return ""  # pragma: no cover - 不会走到


# --------------------------------------------------------------------------
# 对端发来的"要某个东西"的请求（§2.84 实测，2026-10-27）
# --------------------------------------------------------------------------

def parse_download_request(payload: str) -> tuple[int, str]:
    """``0x93`` 的附加段 → ``(序号, "HH:MM")``；解析不了给 ``(-1, "")``。

    实测样本 ``0_15:57`` —— 序号和时间之间是**下划线**（不是条目串那种双冒号）。
    为了容错，``_`` / ``:`` / ``::`` 三种分隔都认：万一别的实现换了分隔符，
    我们不该整条丢掉（丢了树用户那边就是"点了下载没反应"）。
    """
    text = (payload or "").strip("\x00 \t\r\n")
    if not text:
        return -1, ""
    head, _, tail = text.partition("_")
    if not tail:
        # 没有下划线：可能是 `0::15:57` 这种写法
        parts = text.split(SEP)
        if len(parts) >= 2:
            head, tail = parts[0], parts[1]
        else:
            return -1, ""
    try:
        index = int(head.strip())
    except ValueError:
        return -1, ""
    return index, tail.strip()


def parse_get_file_request(payload: str) -> tuple[str, int, str, str]:
    """``0x97`` 的附加段 → ``(相对目录, 序号, "HH:MM", 文件名)``；看不懂给空。

    实测样本（§2.142，``dist_v149/LinX/unknown_cmd/0x0097_01.bin``）::

        \\soft>1<13:39<360FileSetup.exe
        \\soft>78<14:45<mq.tar

    分隔符是 ``>`` ``<`` ``<``（**不是** ``::``）：目录 / 序号 / 时间 / 文件名。
    目录带前导反斜杠，可能为空（= 共享根）；文件名里理论上可能再出现 ``<``，
    所以只切前两个 ``<``，剩下的整段都算文件名。

    ★ 这个载荷**带有名字**，比 ``0x93`` 的"纯序号"更可信：找文件时以
    "目录 + 名字"为主、序号与时间只用来核对。
    """
    text = (payload or "").strip("\x00 \t\r\n")
    if not text:
        return "", -1, "", ""
    folder, sep, rest = text.partition(">")
    if not sep:
        return "", -1, "", ""
    parts = rest.split("<", 2)
    if len(parts) < 3:
        return "", -1, "", ""
    try:
        index = int(parts[0].strip())
    except ValueError:
        return "", -1, "", ""
    # 目录：`\soft` / `\soft\sub` / ``（空 = 共享根）
    rel_dir = folder.replace("/", "\\").strip("\\").strip()
    return rel_dir, index, parts[1].strip(), parts[2].strip()


def parse_open_dir_request(payload: str) -> tuple[int, str, str]:
    """``0x96`` 的附加段 → ``(序号, "HH:MM", 相对路径)``；解析不了给 ``(-1, "", "")``。

    实测样本 ``1::15:57::\\subdir`` —— 按 ``::`` 拆三段：序号 / 时间 / 路径。
    路径带前导反斜杠，这里**只去掉分隔符**，不做任何"拼路径"的动作；
    真正的安全闸在 ``share.resolve()``（三道闸，§2.83）。
    """
    text = (payload or "").strip("\x00 \t\r\n")
    if not text:
        return -1, "", ""
    parts = text.split(SEP)
    if len(parts) < 3:
        return -1, "", ""
    try:
        index = int(parts[0].strip())
    except ValueError:
        return -1, "", ""
    # 中间还可能有空段，时间取第 2 段、路径取**最后一段**（名字里可能有冒号）
    rel_path = SEP.join(parts[2:]).strip().lstrip("\\/")
    return index, parts[1].strip(), rel_path


def hhmm_of(entry: dict) -> str:
    """条目 → 原版请求里用的 ``HH:MM``（拿 mtime 格式化，对不上就空串）。

    原版用"序号 + 修改时间的 HH:MM"定位条目：序号在两次请求之间可能因为
    共享目录变动而错位，带上时间就能在序号对不上时按时间补救。
    """
    stamp = float(entry.get("mtime") or 0)
    if not stamp:
        return ""
    return time.strftime("%H:%M", time.localtime(stamp))
