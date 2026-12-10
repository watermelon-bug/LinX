"""IPMSG / 飞秋(FeiQ) 协议常量。

证据来源与置信度标注：
  [SPEC]   IP Messenger 官方协议规范 (Draft-9) 明确列出 —— 确定性高
  [RE]     对 feiq.exe 3.0.0.1 的静态分析证据（且已逐条人工核对上下文）—— 确定性高
  [LIVE]   与原版飞秋 3.0.0.1 实机互通时抓到的原始报文 —— 确定性高
  [RE→交叉验证]
           命令号来自**独立实现**且该实现**已实测与飞秋互通**。
           本项目采信顺序：``[LIVE] > [RE→交叉验证] > [RE] > [SPEC] > [INFER]``。
           注意独立实现给出的信息里，**"有没有附加段"这类结构约束
           比命令号本身更关键** —— 我们曾经命令号全对、却在结构上翻车。
  [OBS]    对飞秋行为的观测 / 社区实现交叉验证 —— 需运行时复核
  [INFER]  由上下文推断，尚未直接验证 —— 使用前应复核
  [UNTESTED] 数值来自"立即数频次扫描"这类弱证据，**上下文未核对或已证伪**。
           标注为 UNTESTED 的常量**可以在代码里保留**，但**不得当作事实引用**。

对飞秋的逆向证据（feiq.exe, sha256 fae38c93...）：
  - 产品版本 3.0.0.1，Delphi 编写，32 位 PE，2013-04-12 构建
  - 端口常量 2425 在代码中高频出现（LE 123 次）—— 真机报文佐证，可信
  - 资源内含 "兼容飞鸽传书(IPMsg)" 开关菜单
  - 暴露 COM 插件接口 FeiQ.FQBuddy / FeiQ.FQData / FeiQ.FQUi 等 26 个 ProgID
  - Ver 段构造格式串 ``%d%s%d_%d#%ld#%s#%d#%d#%d#%s#%d:%ld:%s:%s:%ld:``
    （地址 ``00ea8710``）—— 见 :func:`feiq_version_string`

⚠️ **关于"私有命令立即数频次"这条证据（已被推翻，留作教训）**：

早期版本这里写过"``0x7A`` 78 次、``0x79`` 72 次、``0xD1`` 15 次 →
确实是活代码，非常量残留"。**这句话是错的**。逐条回查引用上下文后发现：

  - ``0xD1`` 的 15 次全部形如 ``unaff_EBP - 0xd1c`` —— 是**栈帧偏移**，
    与协议命令常量毫无关系；
  - ``0x79`` / ``0x7A`` 大量命中 ``local_8._0_1_ = 0x79``（MSVC 的 EH/SEH
    作用域状态字节）与 ``in_EAX + 0x79``（结构体字段偏移），同样不是命令号。

"立即数在二进制里出现得多" ≠ "它就是协议常量"。反汇编里的小立即数
99% 是偏移量、掩码、状态值。这条弱证据被反复当成"已知条件"引用过
（昵称乱码、附件格式排查时都吃过亏），代价是几轮无效推理。

**但结论要分两层说清楚**，不能从一个极端跳到另一个极端：

  - 那三个**命令号的取值**后来被**独立实现交叉验证**了 —— 见
    :class:`Command` 里"飞秋私有扩展"一节的来源说明，可信度足够。
  - 而"立即数频次"作为**证据方法**确实是无效的，以后再看到类似统计
    不要直接采信，必须回上下文逐条核对。
"""

from __future__ import annotations

import re
from enum import IntEnum, IntFlag

# --------------------------------------------------------------------------
# 基础参数  [SPEC]
# --------------------------------------------------------------------------

PROTOCOL_VERSION = "1"

# --------------------------------------------------------------------------
# 飞秋的 Ver 段（扩展版本串）  [LIVE][RE]
# --------------------------------------------------------------------------
#
# 这是本文件里最"反直觉"的一块：IPMSG 规范要求 Ver 段固定为 ``"1"``，
# 但飞秋把它当成**产品能力信标**用。与原版飞秋 3.0.0.1 实机互通时，
# 它回 ANSENTRY 的原始字节是：
#
#   b'1_lbt6_0#128#A1B2C3D4E5F6#0#0#0#4000#9:1791752969:PC:PC-DEV:6291459:PC\x00\x00'
#     └────────────── Ver ──────────────┘└─PktNo─┘└Name┘└─Host─────┘└Cmd──┘└Extra┘
#
# 与 Ghidra 拿到的格式串 ``%d%s%d_%d#%ld#%s#%d#%d#%d#%s#%d:%ld:%s:%s:%ld:``
# 逐位对齐：
#
#   | 段位 | 说明符 | 实测值           | 含义                              |
#   |------|--------|------------------|-----------------------------------|
#   |  1   | %d     | `1`              | IPMSG 协议版本（规范要求必须为 1）|
#   |  2   | %s     | `_lbt`           | 产品标识（lbt = 作者卢本陶）      |
#   |  3   | %d     | `6`              | 客户端主版本号                    |
#   |  4   | %d     | `0`              | 客户端子版本号                    |
#   |  5   | %ld    | `128`            | 能力/权限标志位                   |
#   |  6   | %s     | `A1B2C3D4E5F6`   | 网卡 MAC（12 位十六进制，无分隔） |
#   |  7   | %d     | `0`              | 未验证                            |
#   |  8   | %d     | `0`              | 未验证                            |
#   |  9   | %d     | `0`              | 未验证                            |
#   | 10    | %s     | `4000`           | 未验证（字符串形式，疑似十六进制）|
#   | 11    | %d     | `9`              | 未验证                            |
#
# 关键结论：
#   * 飞秋**接受** Ver 段为 ``"1"`` 的报文（我们发 ``"1"`` 时它正常回了 ANSENTRY），
#     所以本客户端默认发 ``"1"`` 即可互通；
#   * 但发飞秋格式的串能拿到更完整的对端信息（且更可能被它当成"同类客户端"），
#     因此提供 :func:`feiq_version_string` 供需要保真时使用。

#: 飞秋 Ver 段的产品标识  [LIVE]
FEIQ_VER_TAG = "_lbt"

#: 飞秋 Ver 段的主版本号  [LIVE]
FEIQ_VER_MAJOR = 6

#: 飞秋 Ver 段的第 5 段（能力位）实测值  [LIVE]
FEIQ_VER_FLAG = 128

#: 飞秋 Ver 段的第 10 段实测值（字符串形式）  [LIVE]
FEIQ_VER_TAIL = "4000"

#: 飞秋 Ver 段的第 11 段实测值  [LIVE]
FEIQ_VER_SEQ = 9

#: 匹配飞秋 Ver 段的正则（用于识别对端是否飞秋系客户端）
FEIQ_VER_RE = re.compile(
    r"^(?P<ver>\d+)"
    r"(?P<tag>_[A-Za-z]+)"
    r"(?P<major>\d+)"
    r"_(?P<minor>\d+)"
    r"#(?P<flag>\d+)"
    r"#(?P<mac>[0-9A-Fa-f]{0,12})"
    r"#(?P<f7>\d+)"
    r"#(?P<f8>\d+)"
    r"#(?P<f9>\d+)"
    r"#(?P<tail>[0-9A-Za-z]*)"
    r"#(?P<seq>\d+)$"
)


def feiq_version_string(
    mac: str = "",
    *,
    tag: str = FEIQ_VER_TAG,
    major: int = FEIQ_VER_MAJOR,
    minor: int = 0,
    flag: int = FEIQ_VER_FLAG,
    tail: str = FEIQ_VER_TAIL,
    seq: int = FEIQ_VER_SEQ,
) -> str:
    """构造飞秋格式的 Ver 段。

    :param mac: 12 位十六进制 MAC（不带分隔符）。为空时该段留空。

    生成形如 ``1_lbt6_0#128#A1B2C3D4E5F6#0#0#0#4000#9`` 的串。
    第 7/8/9 段实测恒为 0，语义未验证，此处保持 0。
    """
    clean_mac = re.sub(r"[^0-9A-Fa-f]", "", mac or "")[:12].upper()
    return (
        f"{PROTOCOL_VERSION}{tag}{major}_{minor}"
        f"#{flag}#{clean_mac}#0#0#0#{tail}#{seq}"
    )


def parse_feiq_version(value: str) -> dict[str, object] | None:
    """解析飞秋 Ver 段。不是飞秋格式时返回 ``None``。

    用于识别对端是不是飞秋系客户端，以及取出它的版本号/MAC。
    """
    m = FEIQ_VER_RE.match((value or "").strip())
    if not m:
        return None
    return {
        "protocol": int(m.group("ver")),
        "tag": m.group("tag"),
        "major": int(m.group("major")),
        "minor": int(m.group("minor")),
        "flag": int(m.group("flag")),
        "mac": m.group("mac").upper(),
        "tail": m.group("tail"),
        "seq": int(m.group("seq")),
    }

#: 默认 UDP 端口。消息与成员发现走 UDP，文件传输走 TCP。  [SPEC][RE]
DEFAULT_PORT = 2425

#: 报文最大长度。UDP 广播场景下保守取值，避免分片。  [OBS]
MAX_PACKET_BYTES = 60 * 1024

#: 单个文件传输的 TCP 分块大小。  [OBS]
TRANSFER_CHUNK_BYTES = 64 * 1024

#: ⚠ 已作废，仅留作历史记录（§2.57）。
#:
#: 1.4.8 曾规定"目录清单流先攒够 64KB 再写，小目录整条一次 sendall"，
#: 依据是"头部单独发会让原版接收端判 0 个文件"。**那个结论是错的**：
#: 实测原版发送端自己就是"头部 3076 字节单独写一次，之后条目/内容各自成段"
#: （虚机原版 → 我们，zzq3，分段 3076 / 79 / 115 / 56 字节）。当时的误判
#: 被"条目顺序写反"污染了。现在发送端逐块 sendall，不再聚块。
DIR_SEND_BLOCK_BYTES = 64 * 1024

#: UTF-8 编码（仅在对端声明支持时才使用）。  [SPEC]
DEFAULT_ENCODING = "utf-8"

#: **默认**编解码。这是踩过一次坑才定下来的：
#:
#: 直觉上"新客户端应该用 UTF-8"，但原版飞秋**全程走本地代码页**
#: （中文 Windows = GBK）。反汇编证据（``feiq_report.md`` 行 19575）：
#: 飞秋拼装报文的函数是
#:
#:     wsprintfA(buf, "%d%s%d_%d#%ld#%s#%d#%d#%d#%s#%d:%ld:%s:%s:%ld:", ...)
#:
#: 用的是 **ANSI 版** ``wsprintfA``，且主机名/昵称/正文都以 ``%s`` 直接
#: 落进 ANSI 缓冲区；实测它发来的 42 个报文里**没有一个**带 UTF8OPT。
#: 因此我们若发 UTF-8 字节，飞秋按 GBK 解读 -> 好友列表里出现乱码昵称。
#:
#: 结论：**默认 GBK**；只有对端在中声明了 UTF-8 能力位时才改用 UTF-8。
LEGACY_ENCODING = "gbk"


# --------------------------------------------------------------------------
# 命令字（命令号占 32 位命令字段的低 8 位）  [SPEC]
# --------------------------------------------------------------------------
#
# ⚠️ 这里**必须**用 IntEnum，不能用 IntFlag —— 这是个踩过的坑：
#
# IPMSG 的命令号是**互斥枚举**，不是位标志。但它们的数值恰好满足
# "某些值等于另两个值的按位或"，例如：
#     ANSENTRY = 0x03 = BR_ENTRY(0x01) | BR_EXIT(0x02)
#     RECVMSG  = 0x21 = SENDMSG(0x20)  | BR_ENTRY(0x01)
#     GETFILEDATA = 0x60 = SENDMSG(0x20) | GETINFO(0x40)
#
# 若用 IntFlag 声明，Python 会把这类成员判定为"组合值"而不计入
# 规范成员集合，于是 ``{int(m): m.name for m in Command}`` 只能收到
# 6 个成员（当时 25 个里丢了 19 个），导致 ANSENTRY / RECVMSG / READMSG /
# GETFILEDATA / KNOCK / SENDINPUTING 等全部退化成 ``UNKNOWN_0xXX``，
# 日志与排错完全失真。改用 IntEnum 后**全部成员**都可枚举。
#
# （成员数会随新增命令变化，所以别在文档里写死数字 —— 上面那句"6 个"
#   是当时的历史观测值。判断是否健康用
#   ``tests/test_linx_compat.py::TestCommandEnum``，
#   它比对的是 ``__members__`` 与枚举迭代是否一致。）
#
# 真正的位标志只有高 24 位选项，由 :class:`Option` 用 IntFlag 表达。

class Command(IntEnum):
    NOOPERATION = 0x00000000
    """无操作"""

    BR_ENTRY = 0x00000001
    """成员上线广播"""

    BR_EXIT = 0x00000002
    """成员下线广播"""

    ANSENTRY = 0x00000003
    """应答新成员上线"""

    BR_ABSENCE = 0x00000004
    """切换离开/状态模式（亦用于更新用户名）"""

    BR_ISGETLIST = 0x00000010
    """查询可发主机（旧）"""

    OKGETLIST = 0x00000011
    """可查询主机列表应答"""

    GETLIST = 0x00000012
    """请求主机列表"""

    ANSLIST = 0x00000013
    """主机列表应答"""

    BR_ISGETLIST2 = 0x00000018
    """查询可发主机（新）"""

    SENDMSG = 0x00000020
    """发送消息"""

    RECVMSG = 0x00000021
    """收到消息回执"""

    READMSG = 0x00000030
    """消息已被读"""

    DELMSG = 0x00000031
    """消息被丢弃"""

    ANSREADMSG = 0x00000032
    """读取确认"""

    GETINFO = 0x00000040
    """获取版本信息"""

    SENDINFO = 0x00000041
    """发送版本信息"""

    GETABSENCEINFO = 0x00000050
    """获取离开状态说明"""

    SENDABSENCEINFO = 0x00000051
    """发送离开状态说明"""

    GETFILEDATA = 0x00000060
    """请求以 TCP 传输文件"""

    RELEASEFILES = 0x00000061
    """释放附件资源"""

    GETDIRFILES = 0x00000062
    """请求传输文件夹"""

    # ---- 飞秋私有扩展 ----
    #
    # 权威来源：``compilelife/feiq``（一个用 Qt 写的 Mac 版飞秋，
    # README 明确声明支持"窗口抖动"且"可与飞秋互发表情"）。
    # 它的 ``feiqlib/ipmsg.h`` 第 40-45 行单独用注释 ``//飞秋的扩展协议``
    # 划出这一组，命令号与我们逐条一致：
    #
    #     #define IPMSG_OPEN_YOU  0x00000077//no extra
    #     #define IPMSG_INPUTING  0x00000079//no extra。发送完消息也会跟一条，并且没有7a，why？
    #     #define IPMSG_INPUT_END 0x0000007a//no extra
    #     #define IPMSG_KNOCK     0x000000d1//窗口抖动
    #     #define IPMSG_SENDIMAGE 0x000000c0//发送图片
    #
    # 这是一份**独立实现 + 实测互通**的交叉验证，比静态分析的立即数统计
    # 强得多。但要注意它那句 ``//no extra`` 是**硬约束**：
    # 这几条命令**不带附加段**，因此出站时必须靠
    # :meth:`~linx.protocol.packet.Packet.to_bytes` 补上尾随分隔符，
    # 否则报文会被对端整包丢弃（详见该方法的说明）。
    #
    # 真机抓包复核仍可用 ``tools/knock_probe.py``。
    #
    OPEN_YOU = 0x00000077
    """[RE→交叉验证] 打开对方会话窗口。无附加段"""

    SENDINPUTING = 0x00000079
    """[RE→交叉验证] 正在输入。无附加段。
    参考实现备注：发完一条消息后它也会跟着发一条，且**不发** 0x7A。"""

    SENDINPUTEND = 0x0000007A
    """[RE→交叉验证] 结束输入。无附加段"""

    SENDIMAGE = 0x000000C0
    """[RE→交叉验证] 发送图片，**必须与 ``FILEATTACHOPT`` 同时置位**。
    参考实现的判定是 ``IS_CMD_SET(cmd, 0xC0) && IS_OPT_SET(cmd, FILEATTACHOPT)``

    载荷不是附件清单，而是**分块 JPEG**（真机抓包，README §2.25）::

        <传输号>|<总字节>|<偏移>|<总块数>|<块序号>|<本块长>|0|2|0|<8个0>#
        + \\x00 + <这一块的 JPEG 字节>

    而且**发之前必须先发一条** ``SENDMSG``，正文里带 ``/~#><传输号><B~``
    这个私有标记 —— 那条消息才是"图要放在哪里"的槽位。只发 0xC0 的话，
    飞秋会把数据收下、逐包回执，却**什么都不显示**（2026-10-18 实测）。
    """

    SENDIMAGEACK = 0x000000C1
    """[RE] 图片分块回执。真机抓包：载荷 ``<传输号>|<数字>#``，如 ``8735ab04|1#``。

    每收到一个 0xC0 数据报就回一个（实测 51 个包 → 51 个回执）。
    原版发送端在**收不到回执**时会把整张图重发，实测共发 3 遍
    （643 块 × 3 ≈ 1929 个数据报）；所以我们收到后应当回执，免得白跑两遍。
    """

    GETPUBKEY = 0x00000072
    """[SPEC] 请求公钥（IPMSG 0x72）。无附加段。

    ★ 1.9.96（§2.261）：飞秋 3.0.0.2 会周期性发这条，并挂 1500ms 重发定时器
    （``RETRYMSEC_STR=1500``），**收不到应答就判"用户已下线"**，消息永远发不出去。
    语义尚未定案（取公钥 / 存活探测两种都可能），我们回一条空的 ``0x73`` 先让
    对端走出重发循环，下一步它发什么由 ``unknown_cmd/`` 原样取证。
    """

    ANSPUBKEY = 0x00000073
    """[SPEC] 公钥应答（IPMSG 0x73），``GETPUBKEY`` 的配对命令。"""

    KNOCK = 0x000000D1
    """[RE→交叉验证] 窗口抖动 / 戳一戳。无附加段。

    这个值**是对的**：参考实现的 ``SendKnockContent::cmdId()`` 就是
    ``return IPMSG_KNOCK;``（0xD1），且 ``write()`` 什么都不写。

    那为什么早先实测"发了飞秋没反应"？因为**命令号对、报文格式错** ——
    空附加段的报文少了尾随分隔符，被飞秋整包丢弃了。修的是
    :meth:`~linx.protocol.packet.Packet.to_bytes`，不是命令号。
    这也是个教训：症状（对端无反应）指向的层次可能是格式而非语义。"""

    # ---- 本复写版自己的扩展（1.6.0，§2.82 / §2.83） ----
    #
    # ⚠️ 这三条**不是**飞秋的东西，不要拿它们去和原版做互通实验。
    # 选号原则：IPMSG 规范把 0x00~0x7F 留给命令，飞秋已占用
    # 0x77(OPEN_YOU) / 0x79 / 0x7A（输入状态）与 0xC0 / 0xC1（分块图片），
    # 所以取紧挨着的 **0x7C~0x7F 这段空档**，一条一条往外用：
    #
    #   | 命令 | 用途                            | 对端是原版飞秋时 |
    #   |------|---------------------------------|------------------|
    #   | 0x7C | 请求下载共享目录里的某个文件       | 不认识 ⇒ 静默丢弃 |
    #   | 0x7E | 请求对方的共享文件列表            | 不认识 ⇒ 静默丢弃 |
    #   | 0x7F | 应答共享文件列表                 | 不认识 ⇒ 静默丢弃 |
    #
    # ★ 原 0x7B（私有群聊）**已删除**（1.8.0，2026-11-05）：群消息改走原版
    #   自己的通道 —— UDP 组播 `226.81.9.8:2425`、命令 `0x400023`、
    #   Blowfish-CBC 载荷（§2.89）。那条通道原版**认**，所以群聊不再是
    #   "只在本版之间生效"，也不需要私有命令号。
    #
    # "不认识就静默丢弃"是本项目**实测过的**行为：我们早先不认识 0x1D8 /
    # 0xD2 / 0x77 时就是当"暂未处理的命令"记一行日志然后继续（§2.22），
    # 飞秋对未知命令的做法一样 —— 它每次都回了 RECVMSG 回执却没有下文。
    #
    # 代价要说清楚：**文件共享仍然只在两个「邻讯」之间生效**（另有
    # 原版那条 0x94/0x95 通道，见 §2.84），对原版飞秋既不隐藏也不报错。

    SHAREGET = 0x0000007C
    """[本版私有] 请求下载对方共享目录里的某个文件。

    附加段是**一个 JSON 字符串**（``json.dumps(名字)``，``ensure_ascii=True``）
    —— 全 ASCII，报文按 GBK 还是 UTF-8 编码都不影响还原（§2.83）。
    """

    SHARELISTREQ = 0x0000007E
    """[本版私有] 请求对方的共享文件列表。无附加段。"""

    SHARELISTANS = 0x0000007F
    """[本版私有] 共享文件列表应答。

    附加段是一个 JSON 数组（同样 ``ensure_ascii=True``）::

        [{"name": "报告.pdf", "size": 12345, "mtime": 1761465000, "dir": false}, ...]

    用 JSON 而不是"一行一个、竖线分隔"：文件名里出现 ``|`` / 换行 / 中文时
    分隔符方案要么转义要么炸，而 ``ensure_ascii=True`` 的 JSON 天然解决
    编码问题（纯 ASCII，与报文编码无关）。
    """

    # ---- 原版飞秋自己的「文件共享」（§2.84，实测逆出）----
    #
    # ★ 这一组**不是**我们发明的，是原版 `feiq.exe` 真实在用的命令 ——
    #   对端是原版飞秋时能互通。两条列表通道并存：
    #     * 0x94 / 0x95：公开（无密码）列表，谁都能问
    #     * 0x90 / 0x91：走"共享密码"的那一套，`0x92` 提交密码
    #   实测对端（飞秋 2013 正式版）: 发 0x94 → 回 0x95；发 0x92 带错密码
    #   → 回 0x91 且载荷是 ASCII 错误串 `Error:Password not correct!`。
    #
    # 条目格式（`::` 分隔、末尾一个 `\\x00`）::
    #
    #     序号::名称::类型::大小::修改时间::下载次数
    #
    # 实测样本（对端共享了一个 262.5MB 的 `software` 目录）::
    #
    #     0::software::0::275331439::2026-10-23 23:41:16::0
    #
    # 大小 275331439 = 262.5MB、时间与界面一致 ⇒ 字段位置确认无误。
    # **一条条目一个报文**（多条目就是多条 0x95）。

    SHARE_LIST_REQ = 0x00000090
    """[原版飞秋] 请求共享列表（走密码那套）。无附加段。应答 ``SHARE_LIST_ANS``。"""

    SHARE_LIST_ANS = 0x00000091
    """[原版飞秋] 共享列表应答。载荷是条目串，或以 ``Error:`` 开头的错误串。

    已知错误串（原版界面按它分流，见 §2.84）::

        Error:Input Password!            对方设了共享密码，请先输入密码
        Error:Password not correct!      密码不对
        Error:Password Tip!              密码提示
    """

    SHARE_PWD = 0x00000092
    """[原版飞秋] 提交共享密码。附加段是密码原文（不加引号、不转义）。"""

    SHARE_DOWNLOAD_REQ = 0x00000093
    """[原版飞秋] 请求下载共享列表里的**某一项**。附加段是 ``序号_HH:MM``。

    实测样本（我们共享了 ``probe.txt``(序号 0) 和 ``subdir``(序号 1)，
    修改时间都是 ``2026-10-27 15:57:01``，对端选中 probe.txt 点「下载」）::

        0_15:57

    拆开就是「序号 0」+「修改时间的 HH:MM」。序号**就是我们发出去的序号**
    （见 :func:`linx.model.share_proto.encode_entry` 的第 1 段），对端原样存下再
    回传；带时间是为了防止"两次要清单之间共享目录变了、序号错位"。
    解析见 :func:`linx.model.share_proto.parse_download_request`。

    收到之后要做的是**我方主动发文件**（``SENDMSG|FILEATTACHOPT`` 邀约），
    不是回一个"同意/拒绝" —— IPMSG 的文件传输天生是 push 模型（§2.46）。
    """

    SHARE_GET_FILE_REQ = 0x00000097
    """[原版飞秋] 请求下载共享目录里的**某一个具体文件**（§2.142）。

    ★★ 1.9.3 实测（用户点「下载」仍无反应）：原版在**从聊天窗打开的那扇
    共享窗**里点下载，发的**不是** ``0x93``，而是这条 ``0x97``。载荷是
    ``\\相对目录>序号<HH:MM<文件名``，三个分隔符依次是 ``> < <``：

    ===========================  ==================================
    实测原始报文（``unknown_cmd/0x0097_01.bin``，109 字节）
    --------------------------------------------------------------------
    ``...:151:\\soft>1<13:39<360FileSetup.exe``
    ``...:151:\\soft>78<14:45<mq.tar``
    ===========================  ==================================

    * ``\\soft`` —— 那个文件所在的**相对目录**（带前导反斜杠，可能为空=共享根）；
    * ``1`` / ``78`` —— 我们发出去那一层清单里的**序号**；
    * ``13:39`` / ``14:45`` —— 该条目的 ``HH:MM``（和 ``0x93`` 同一套防错位口径）；
    * ``360FileSetup.exe`` —— 文件名。

    注意：``0x93`` 与这条**并存**。``0x93`` 只给 ``序号_HH:MM``，定位靠序号；
    ``0x97`` 额外给了目录和文件名，**优先按路径 + 名字找**，序号/时间只用来
    核对方是同一条。两条都必须应答，少一条用户看到的就是"点下载没反应"。
    """

    SHARE_OPEN_DIR_REQ = 0x00000096
    """[原版飞秋] 请求**打开共享列表里的某个目录**（界面上的「双击打开目录」）。

    附加段比 ``0x93`` 多带一个相对路径，实测样本::

        1::15:57::\\subdir

    按 ``::`` 拆成三段：``序号`` / ``HH:MM`` / ``\\目录名``。路径带前导反斜杠，
    **必须**当敌人给的字符串处理：剥掉前导分隔符后再走 ``share.resolve()``
    那三道闸（§2.83），否则就是个任意目录读取漏洞。

    ★★ 1.9.1（§2.136）：**原版界面自己发的是 ``0x98``，不是这条**。这条仍然
    能用（发出去对端会回 ``0x95``），但别再拿它当"原版就是这么发的"依据 ——
    详见 :data:`SHARE_OPEN_DIR_PUB_REQ`。
    """

    SHARE_OPEN_DIR_PUB_REQ = 0x00000098
    """[原版飞秋] 进共享目录 —— **原版实际发的就是这条**（§2.136）。

    载荷与 :data:`SHARE_OPEN_DIR_REQ` 完全同构（``序号::HH:MM::\\相对路径``），
    区别只在**应答命令号不一样**。实测（2026-11-19，对端 172.28.88.232 /
    飞秋 3.0.0.1，从临时端口发，`tools/_tmp_probe_098.py`）::

        发 0x98  7::17:14::\\PerfLogs
        ← 回 0x99  7::..::0::0::2019-12-07 17:14:52::0
        发 0x96  7::17:14::\\PerfLogs
        ← 回 0x95  7::..::0::0::2019-12-07 17:14:52::0

    两条都通，但**回复形状得跟请求形状走**：``0x96`` 用 ``0x95`` 回，
    ``0x98`` 用 ``0x99`` 回。我们以前只认 ``0x96``，于是原版双击我们的共享
    目录时，那条 ``0x98`` 落进"暂未处理的命令"，它一直等应答 ⇒ 界面一片空白
    （用户报的"点进去是空白"就是这个）。
    """

    SHARE_OPEN_DIR_PUB_ANS = 0x00000099
    """[原版飞秋] ``SHARE_OPEN_DIR_PUB_REQ`` 的应答，载荷同 ``0x95``（一条一个报文）。

    ★ 目录清单里**第一条是 ``..``**：序号沿用请求里那个序号、类型当目录。
    实测那条就是 ``7::..::0::0::2019-12-07 17:14:52::0``；少了它，对端进到
    下一层就没有"回上一级"的行。
    """

    SHARE_PUB_REQ = 0x00000094
    """[原版飞秋] 请求公开（无密码）共享列表。无附加段。"""

    SHARE_PUB_ANS = 0x00000095
    """[原版飞秋] 公开共享列表应答。载荷同 ``SHARE_LIST_ANS``（一条一个报文）。"""

    @property
    def base(self) -> int:
        """取低 8 位命令号"""
        return int(self) & 0x000000FF


# --------------------------------------------------------------------------
# 选项位（占 32 位命令字段的高 24 位）  [SPEC]
# 注意：0x00000100 与 0x00000200 在"模式"与"发送"语境下含义不同，
# 与官方规范一致，属历史设计。
# --------------------------------------------------------------------------

class Option(IntFlag):
    # 模式类选项
    ABSENCEOPT = 0x00000100
    """离开模式（用于 BR_* / ANSENTRY）"""

    SERVEROPT = 0x00000200
    """服务器模式（保留）"""

    DIALUPOPT = 0x00010000
    """拨号环境：以单播方式发送成员识别命令"""

    # 发送类选项
    SENDCHECKOPT = 0x00000100
    """发送确认：要求对方回 RECVMSG 回执"""

    SECRETOPT = 0x00000200
    """密文信封模式"""

    BROADCASTOPT = 0x00000400
    """广播消息"""

    MULTICASTOPT = 0x00000800
    """多播（多选发送）"""

    NOPOPUPOPT = 0x00001000
    """不弹窗（已废弃）"""

    AUTORETOPT = 0x00002000
    """自动回复（防乒乓）"""

    RETRYOPT = 0x00004000
    """重发标记（获取主机列表时使用）"""

    PASSWORDOPT = 0x00008000
    """锁定"""

    NOLOGOPT = 0x00020000
    """不记录日志"""

    NEWMUTIOPT = 0x00040000
    """新版多播（保留）"""

    NOADDLISTOPT = 0x00080000
    """不通知列表外成员"""

    READCHECKOPT = 0x00100000
    """密文信封的已读确认"""

    FILEATTACHOPT = 0x00200000
    """附带文件"""

    ENCRYPTOPT = 0x00400000
    """加密"""

    UTF8OPT = 0x00800000
    """[OBS] 附加数据为 UTF-8"""

    CAPUTF8OPT = 0x01000000
    """[OBS] 支持 UTF-8"""

    ENCEXTMSGOPT = 0x02000000
    """[OBS] 扩展消息加密"""

    CLIPBOARDOPT = 0x04000000
    """[OBS] 剪贴板内容"""

    CAPFILEENCOPT = 0x08000000
    """[OBS] 支持文件名加密"""

    # 组合
    SECRETEXOPT = READCHECKOPT | SECRETOPT
    """密文信封（含已读确认）"""


#: 判定"对端是否在用 UTF-8"的掩码。
#:
#: 两个位都算能力声明：
#:   - ``UTF8OPT``    本包的附加数据（含昵称/正文）是 UTF-8；
#:   - ``CAPUTF8OPT`` 对端**支持** UTF-8（老客户端发别的包时也会带上）。
#: 实测飞秋两个位都不带 -> 就是我们该切回 GBK 的信号。
UTF8_OPTIONS = 0x00800000 | 0x01000000


# --------------------------------------------------------------------------
# 附件文件属性（fileattr 低 8 位为文件类型）  [SPEC]
# --------------------------------------------------------------------------

class FileType(IntFlag):
    REGULAR = 0x00000001
    """普通文件"""

    DIR = 0x00000002
    """目录"""

    RETPARENT = 0x00000003
    """返回上级（目录递归结束标记）"""

    SYMLINK = 0x00000004
    """符号链接"""

    CDEV = 0x00000005
    """字符设备"""

    BDEV = 0x00000006
    """块设备"""

    FIFO = 0x00000007
    """FIFO"""

    RESFORK = 0x00000008
    """资源分支（Mac）"""


class FileAttr(IntFlag):
    """附件文件扩展属性（fileattr 高 24 位）  [SPEC]"""

    RONLYOPT = 0x00000100
    HIDDENOPT = 0x00000200
    EXHIDDENOPT = 0x00000400
    ARCHIVEOPT = 0x00000800
    SYSTEMOPT = 0x00001000


#: 附件条目内的字段编号，格式为 ``name:key=value,key=value,...``  [SPEC]
ATTR_FILENAME = 0x01
ATTR_SIZE = 0x02
ATTR_MTIME = 0x03
ATTR_CTIME = 0x04
ATTR_ATIME = 0x05
ATTR_CREATETIME = 0x06
ATTR_UID = 0x0B
ATTR_GID = 0x0C
ATTR_PERM = 0x0D
ATTR_MAJORNO = 0x0E
ATTR_MINORNO = 0x0F
ATTR_ALIASFNAME = 0x10
ATTR_UNICODEFNAME = 0x11

#: 附件列表的报文分隔符  [SPEC]
FILE_ATTR_SEPARATOR = "\x07"
ATTACH_PAYLOAD_SEPARATOR = "\0"


# --------------------------------------------------------------------------
# 飞秋用户状态  [RE]（由菜单资源 389 提取，共 10 种）
# --------------------------------------------------------------------------

ABSENCE_STATES: dict[int, str] = {
    0x00: "在线",
    0x01: "暂离",
    0x02: "用餐",
    0x03: "开会",
    0x04: "来客",
    0x05: "出去",
    0x06: "回家",
    0x07: "很困",
    0x08: "工作",
    0x09: "隐身",
}

#: 飞秋把状态与个性签名拼接后放入附加段，分隔符为 \\0  [OBS]
ABSENCE_SIGNATURE_SEPARATOR = "\0"


# --------------------------------------------------------------------------
# 文件系统布局（来自 feiq.exe 字符串资源）  [RE]
# --------------------------------------------------------------------------

#: 工作目录结构，%s 为程序目录
PATHS = {
    "root": r"%s\linx",
    "db": r"%s\linx\db\winfo.db",
    "resume_db": r"Db\resumefile.db",
    "skin": r"%s\linx\skin\skin%08x.bmp",
    "log": r"%s\Log\log(%s).txt",
    "custom_face": r"%s\linx\CustomFace",
    "recv_face": r"%s\linx\RecvFace\%08x.gif",
    "send_face": r"%s\linx\SendFace\%08x.gif",
    "appbox": r"%s\linx\AppBox",
    "plugin_ext": ".fpf",
}

#: 飞秋的窗口类名（用于与本机运行中的飞秋实例互操作/诊断）  [RE]
WINDOW_CLASSES = (
    "FeiQMainHideDlg",
    "FeiQMainFrm",
)


# --------------------------------------------------------------------------
# 工具函数
# --------------------------------------------------------------------------

def encode_command(command: Command, *options: Option) -> int:
    """把命令字与选项位合成 32 位命令字段。"""
    value = command.base
    for opt in options:
        value |= int(opt)
    return value & 0xFFFFFFFF


def decode_command(value: int) -> tuple[int, int]:
    """拆分 32 位命令字段为 (命令号, 选项位)。"""
    return value & 0x000000FF, value & 0xFFFFFF00


def has_option(value: int, option: Option) -> bool:
    """判断命令字段中是否置位了某选项。"""
    return bool(value & int(option))


#: 命令号 -> 名称。
#:
#: 用 ``__members__`` 而非 ``for m in Command`` 建表：前者会把**全部**
#: 声明的名字都纳入（包括将来可能出现的同值别名），配合 ``setdefault``
#: 让先声明的名字胜出，避免别名覆盖规范名。
_COMMAND_NAMES: dict[int, str] = {}
for _name, _member in Command.__members__.items():
    _COMMAND_NAMES.setdefault(int(_member), _name)
del _name, _member

#: 这些命令字段里的 0x100 表示"离开模式"而非"要求回执"
_MODE_COMMAND_BASES: frozenset[int] = frozenset(
    int(c)
    for c in (
        Command.BR_ENTRY,
        Command.BR_EXIT,
        Command.ANSENTRY,
        Command.BR_ABSENCE,
        Command.BR_ISGETLIST,
        Command.OKGETLIST,
        Command.GETLIST,
        Command.ANSLIST,
        Command.BR_ISGETLIST2,
    )
)


def command_name(value: int) -> str:
    """把命令字段翻译成可读名称，便于日志与调试。

    例：``BR_ENTRY(0x00800001) options=UTF8OPT``
    """
    base, flags = decode_command(value)
    name = _COMMAND_NAMES.get(base) or f"UNKNOWN_0x{base:02X}"

    opts: list[str] = []
    for opt in Option:
        opt_value = int(opt)
        # 只处理单比特项；组合项（如 SECRETEXOPT）单独判定
        if opt_value == 0 or (opt_value & (opt_value - 1)) != 0:
            continue
        if not (flags & opt_value):
            continue
        if opt is Option.ABSENCEOPT:
            # 0x100 在"模式"和"发送"两个语境下含义不同（规范的历史设计）
            opts.append("ABSENCEOPT" if base in _MODE_COMMAND_BASES else "SENDCHECKOPT")
        else:
            opts.append(opt.name)

    if flags & int(Option.SECRETOPT) and flags & int(Option.READCHECKOPT):
        opts = [o for o in opts if o not in ("SECRETOPT", "READCHECKOPT")]
        opts.append("SECRETEXOPT")

    return f"{name}(0x{value:08X}) options={'|'.join(opts) if opts else '-'}"
