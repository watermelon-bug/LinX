"""群聊（§2.82 / §2.85）—— 本地群组的数据形状 + 私有命令 ``0x7B`` 的附加段编解码。

原版飞秋**有**群聊，但那是"服务器端群"：群成员表存在它自己的服务器上，
客户端拿的是服务器下发的群列表。我们没有服务器，也拿不到别人的群成员表，
所以这里的群是**本地定义**的：

    settings.chat_groups = [
        {"id": "3f7a1c02", "no": "1143121437", "name": "研发组",
         "members": ["192.168.1.22", ...], "owner": "(A1B2C3D4E5F6)",
         "created_at": "2026-10-31 13:49:56", ...},
    ]

★ 1.7.9：字段**照原版「新建群」对话框实测**补齐（§2.85）。原版那个对话框
一共 15 个控件，除了群名称还有群号码、群主、群主密码+确认、管理员密码+确认、
群简介、群公告、允许搜索。这里逐个落成字段，缺一个界面上就没地方存。
``id`` 仍然是我们内部的稳定键（``grp:`` 会话前缀用它），``no`` 才是
界面上那个「群号码」—— 原版新建时**随机生成**一个 10 位十进制数
（实测两次：1591921859 / 1143121437），不是时间戳也不是序号。

发消息时对**每个在线成员单播**一条私有 ``GROUPMSG(0x7B)``。收的一方：
本地没有这个群号就自动建一个（成员先记成"发消息的人"），这样他能直接回复。
于是群是"大家一起长出来的"，不需要谁来维护成员表。

为什么不用 ``SENDMSG`` + 正文前缀：那样原版飞秋会把前缀当正文显示出来
（用户拿截图逐字比，一定会看到 `#G3f7a1c02#`）。私有命令对它是未知命令，
静默丢弃、不显示、不报错。代价写在 ``Command.GROUPMSG`` 的说明里：
群聊只在两个「邻讯」之间生效。
"""

from __future__ import annotations

import re
import time
import uuid
from typing import Any, Iterable, Optional

#: 群会话在历史库里的"对端 IP"前缀。
#:
#: 群消息也要落库、也要在「查看聊天记录」里能看到，而历史库是按
#: ``peer_ip`` 分会话的。用一个**不会和真实 IP 撞车**的伪 IP
#: （``grp:<群号>``）当键，就能白拿整套历史读写/导出/分页，
#: 一行适配代码都不用写 —— 记录窗里它会显示成一条独立会话。
GROUP_SESSION_PREFIX = "grp:"

#: 群号码的上限 = ``uint32``。
#:
#: 原版报文里的群号是 ``uint32``（``3956353111`` 落地成 ``57 28 d1 eb``，
#: 小端），"群标识"就是它的 8 位十六进制。超过这个数的号码根本进不了报文 ——
#: 曾经 ``new_group_no()`` 能生成到 ``9_999_999_999``，那 57% 的群是
#: **发不出任何群消息**的，界面上却看不出来（§2.90）。
MAX_GROUP_NO = 0xFFFFFFFF


def group_session_id(group_id: str) -> str:
    """群 → 历史库里的伪 peer_ip。"""
    return f"{GROUP_SESSION_PREFIX}{group_id}"


def is_group_session(peer_ip: str) -> bool:
    return (peer_ip or "").startswith(GROUP_SESSION_PREFIX)


def group_id_of(peer_ip: str) -> str:
    """伪 peer_ip → 群号（不是群会话时返回空串）。"""
    if not is_group_session(peer_ip):
        return ""
    return peer_ip[len(GROUP_SESSION_PREFIX):]


def new_group_id() -> str:
    """8 位十六进制**内部**键。短是为了在一行日志里看得清，冲突概率足够低。"""
    return uuid.uuid4().hex[:8]


def new_group_no() -> str:
    """群号码：10 位十进制随机数，**首位不为 0**。

    取证（§2.85）：原版「新建群」对话框里「群号码:」框是**只读**的
    （编辑框 style ``0x50810880`` 含 ``ES_READONLY``），每次打开都预填一个
    不同的 10 位数 —— 实测两次分别是 ``1591921859`` 和 ``1143121437``。
    既不是时间戳（那两次只差几分钟却是毫无关系的两个数），也不是自增序号
    （本机只建过一个群，第二次反而是更小的数）。

    ★ 上限是 ``0xFFFFFFFF``（1.8.2）：这个号码在**原版报文里是 uint32**，
    而"群标识"就是它的 8 位十六进制写法（§2.90）。生成超过 uint32 的号码，
    这个群就永远写不进报文 —— 表现出来就是"建了群，发不出消息也邀请不了人"。
    """
    import random

    return str(random.randint(1_000_000_000, MAX_GROUP_NO))


def wire_gid_of(no: str) -> str:
    """群号码 → 原版群标识（8 位十六进制小写）。

    实测（§2.90）：原版群号 ``3956353111`` 的报文里群标识是 ``ebd12857``，
    正好是它的十六进制；``2147246063`` → ``7ffc5fef`` 同样成立。
    **不是哈希，就是 uint32 的十六进制。**

    返回空串表示这个号码写不进报文（空的 / 非数字 / 超出 uint32）。
    """
    try:
        value = int(str(no).strip())
    except (TypeError, ValueError):
        return ""
    if value <= 0 or value > MAX_GROUP_NO:
        return ""
    return "%08x" % value


def _derive_no(group_id: str) -> str:
    """老数据没有 ``no`` 时，用 ``id`` 稳定地推一个 10 位群号码出来。

    必须是**稳定**的：群号码会出现在窗口标题里，每次打开都变会让人以为
    群变了。取 md5 的前 8 个 hex 位再取模，冲突概率对"本地几十个群"足够。
    """
    import hashlib

    digest = hashlib.md5((group_id or "").encode("utf-8")).hexdigest()
    return str(int(digest[:8], 16) % (MAX_GROUP_NO - 1_000_000_000) + 1_000_000_000)


def stamp(group: dict, by: str = "") -> None:
    """盖「修改时间 / 群资料最近修改人」—— 原版这两个字段都显示在对话框里。"""
    import datetime

    group["modified_at"] = now_text()
    if by:
        group["modified_by"] = by


def now_text() -> str:
    """原版时间格式：``2026-10-31 13:49:56``（实测「创建时间」框里就是这个形状）。"""
    import datetime

    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


#: 身份（原版密码框里那三个单选钮，默认停在「成员」上）
IDENTITY_OWNER = "owner"
IDENTITY_ADMIN = "admin"
IDENTITY_MEMBER = "member"

IDENTITY_LABELS = {
    IDENTITY_OWNER: "群主",
    IDENTITY_ADMIN: "管理员",
    IDENTITY_MEMBER: "成员",
}


def identity_ok(group: dict, identity: str, password: str) -> bool:
    """校验「身份 + 密码」。

    照原版实测（§2.85）：标题写的是 ``请输入群主密码或管理员密码``，但三个
    单选钮默认停在**成员**上；群主/管理员各自只比对**自己那个**密码。
    没设密码的群（原版允许留空）任何人选任何身份都放行 —— 实测空密码选
    「群主」点确定，直接就进了「修改群资料」。
    """
    if identity == IDENTITY_OWNER:
        want = str(group.get("pwd_owner") or "")
    elif identity == IDENTITY_ADMIN:
        want = str(group.get("pwd_admin") or "")
    else:
        return True
    return (password or "") == want


def can_edit_profile(group: dict, identity: str) -> bool:
    """群主和管理员都能改群资料；成员不行。"""
    return identity in (IDENTITY_OWNER, IDENTITY_ADMIN)


def can_manage_members(group: dict, identity: str) -> bool:
    """成员管理同样只对群主/管理员开放。"""
    return identity in (IDENTITY_OWNER, IDENTITY_ADMIN)


# --------------------------------------------------------------------------
# 群列表（settings.chat_groups，容错读取）
# --------------------------------------------------------------------------

def normalize(raw: Any) -> list[dict]:
    """把磁盘上的原始值收拾成 ``[{id, name, members}]``。

    为什么要容错：这份数据在 ``settings.json`` 里，用户手改、或者被旧版本
    写过半截的可能性都存在。**一条坏的不能让整张群列表消失** ——
    静默跳过坏的、留下好的。
    """
    out: list[dict] = []
    seen: set[str] = set()
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        gid = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip()
        if not gid or not name or gid in seen:
            continue
        members = [
            str(m).strip() for m in (item.get("members") or []) if str(m).strip()
        ]
        # 去重但保序：成员顺序就是群窗里的显示顺序
        uniq: list[str] = []
        for ip in members:
            if ip not in uniq:
                uniq.append(ip)
        seen.add(gid)
        # ★ 1.8.2：群号码必须落在 uint32 内，否则推不出群标识（§2.90）。
        #   本地群的号码从来没进过任何报文（纯界面展示），重算一次没有副作用；
        #   而 1.8.2 之前生成到 9_999_999_999 的号码有一多半是废的。
        no = str(item.get("no") or "").strip()
        if not wire_gid_of(no):
            no = _derive_no(gid)
        out.append(
            {
                "id": gid,
                # ★ 1.7.9：群号码。老数据没有 ⇒ 由 id 推一个稳定的出来，
                #   而不是留空（留空会让窗口标题变成"群()"）。
                "no": no,
                "name": name,
                "members": uniq,
                "owner": str(item.get("owner") or "").strip(),
                "created_at": str(item.get("created_at") or "").strip(),
                "modified_at": str(item.get("modified_at") or "").strip(),
                "modified_by": str(item.get("modified_by") or "").strip(),
                "intro": str(item.get("intro") or ""),
                # ★ 1.7.8：「新建群」对话框里的另外两个字段（官方说明 30.txt）。
                #   老数据没有这两项 ⇒ 空串 / False，不是"缺字段就丢掉整条"。
                "notice": str(item.get("notice") or ""),
                "pwd_owner": str(item.get("pwd_owner") or ""),
                "pwd_admin": str(item.get("pwd_admin") or ""),
                "searchable": bool(item.get("searchable")),
                # ★ 1.8.0：「原版群」标识（README §2.89）。
                #   非空表示这个群跑的是**原版飞秋的群消息通道**：UDP 组播
                #   226.81.9.8:2425、命令 0x400023、Blowfish-CBC 加密载荷。
                #   值就是报文里那个 8 位十六进制群标识（如 4422a61d）。
                #   ★ 1.8.2 起**本地建的群也自动有**了 —— 它就是群号码的
                #   十六进制，没有它这个群发不出消息也邀请不了人（§2.90）。
                #   ★ 1.8.6：**以群号码为准重算**，不能照单全信存下来的值。
                #   1.8.5 之前「新建群」会事后覆盖 no 却不改 wire_gid，老配置里
                #   这两个字段对不上；原版按群号 hex 认群，对不上就静默丢包。
                #   这行同时把用户已经建坏的群在加载时**自愈**。
                "wire_gid": wire_gid_of(no)
                or str(item.get("wire_gid") or "").strip().lower(),
                # ★★ 1.8.17（2026-11-11 真机定案，README §2.105）：**群共享目录**。
                #
                # 这个字段是 1.8.5 加的，但 ``normalize()`` 的白名单里一直没它 ⇒
                # **每次加载都会把它丢掉**（只在内存里丢，文件本身没变，所以肉眼
                # 看不出来）。后果连锁：
                #   ① ``engine.share_items()`` 里那条"把群共享并进对外根清单"永远
                #      是空循环 ⇒ 原版来问 ``0x94`` 时我们回的是**空清单**
                #      （实测抓包：`...:149:\x00\x00`，一条条目都没有）；
                #   ② 群共享窗自己也看不到"我共享了什么"。
                # 真机现象就是用户报的「复刻版也共享了目录，原版刷新也看不到」。
                # 别删这一行：它属于"写了却不生效"那一类静默失败（MEMORY-bugs）。
                "share_paths": [
                    str(p).strip()
                    for p in (item.get("share_paths") or [])
                    if str(p).strip()
                ],
                # ★ 1.8.17：同一类问题 —— 群消息设置（``block_all`` 等）也是
                #   落盘字段，之前同样被丢掉 ⇒ 用户勾了「屏蔽群消息」，重启就失效。
                "msg_options": (
                    dict(item.get("msg_options"))
                    if isinstance(item.get("msg_options"), dict) else {}
                ),
                # ★★ 1.8.33：**又是白名单漏项**，和上面 ``share_paths`` 同一个坑
                #   （§2.105 那条的翻版，README §2.121）。
                #   ``share_entries`` 是"我在这个群共享了哪些条目"的落盘副本，
                #   ``engine._group_share_local()`` 直接读它当 0x9B 的内容。
                #   白名单里没有它 ⇒ **每次加载就在内存里丢掉**（文件本身还在，
                #   所以肉眼看不出来），等程序因为任何原因落盘（改设置、退出保存），
                #   文件里那份也被抹平 —— 之后我们答 0x9B 就是**空清单**，
                #   原版一刷新，我们那两行就"消失"了。
                #
                #   实证（2026-11-14）：1.8.31 启动一次后 ``settings.json``
                #   从 3424 字节变 2771 字节，``share_entries`` **整个键消失**。
                "share_entries": [
                    {
                        "name": str(e.get("name") or "").strip(),
                        "kind": str(e.get("kind") or "文件"),
                        "size": str(e.get("size") or ""),
                        "size_bytes": _as_int(e.get("size_bytes")),
                        "mtime": str(e.get("mtime") or ""),
                        "downs": str(e.get("downs") or ""),
                        "from": str(e.get("from") or ""),
                        "path": str(e.get("path") or ""),
                        # 原版给条目分配的**持久序号**（点「下载」的句柄，§2.117）
                        "seq": e.get("seq"),
                    }
                    for e in (item.get("share_entries") or [])
                    if isinstance(e, dict) and str(e.get("name") or "").strip()
                ],
                # ★★ 1.8.41（§2.130）：**同一个白名单坑第三次出现**。
                #   ``engine._on_group_share_list()`` 把原版 0x9B 报来的清单写进
                #   ``group["remote_share_entries"][ip]``，再由 ``groups_changed``
                #   落盘；但这里没把它列进白名单 ⇒ 每次启动 ``groups()`` 调
                #   ``normalize()`` 时**在内存里静默抹掉**，随后任意一次自动保存
                #   会把文件里那份也覆盖没。1.8.39/v140 真机明明收到了 A 的两条
                #   共享（截图 _ref/v140_group_share.png），换到 v141 就"又看不到
                #   原版群共享了" —— 不是网络、不是显示层，就是这一行缺失。
                #   对照 §2.105 ``share_paths`` / §2.121 ``share_entries``，
                #   教训一字不差：**新增落盘字段必须同步进 normalize 白名单**。
                "remote_share_entries": _norm_remote_share(
                    item.get("remote_share_entries")
                ),
            }
        )
    return out


def _norm_remote_share(raw: Any) -> dict[str, list[dict]]:
    """清洗 ``{对端 IP: [清单条目]}``，坏条目不许把整份缓存带崩。"""
    out: dict[str, list[dict]] = {}
    if not isinstance(raw, dict):
        return out
    for ip, entries in raw.items():
        key = str(ip or "").strip()
        if not key or not isinstance(entries, list):
            continue
        rows: list[dict] = []
        for e in entries:
            if not isinstance(e, dict):
                continue
            name = str(e.get("name") or "").strip()
            if not name:
                continue
            rows.append({
                "name": name,
                "kind": str(e.get("kind") or "").strip(),
                "size": str(e.get("size") or ""),
                "size_bytes": _as_int(e.get("size_bytes")),
                "mtime": str(e.get("mtime") or ""),
                "downs": str(e.get("downs") or "0"),
                "from": str(e.get("from") or ""),
                "path": str(e.get("path") or ""),
                # 原版给的序号是「下载」的唯一句柄（§2.117），必须留着
                "seq": e.get("seq"),
                "ip": str(e.get("ip") or key),
            })
        out[key] = rows
    return out


def _as_int(value: Any) -> int:
    """``"1.8MB"`` / ``None`` / ``""`` 都别炸，能转就转，转不了给 0。"""
    try:
        return int(value)                     # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def find(groups: Iterable[dict], group_id: str) -> Optional[dict]:
    for g in groups:
        if g.get("id") == group_id:
            return g
    return None


def find_by_name(groups: Iterable[dict], name: str) -> Optional[dict]:
    name = (name or "").strip()
    for g in groups:
        if g.get("name") == name:
            return g
    return None


def find_by_wire(groups: Iterable[dict], wire_gid: str) -> Optional[dict]:
    """按**原版群标识**（``wire_gid``）找本地群。"""
    wire_gid = (wire_gid or "").strip().lower()
    if not wire_gid:
        return None
    for g in groups:
        if (g.get("wire_gid") or "") == wire_gid:
            return g
    return None


def attach_wire(
    groups: list[dict],
    wire_gid: str,
    member_ip: str = "",
    name: str = "",
) -> dict:
    """给某个原版群建一个本地群条目，或把已存在的补上成员。

    为什么是"就地建一个"：原版的群消息里**只有** ``wire_gid`` 和正文，
    既没有群名也没有群号 —— 群名只在它自己的 ``feiq.ini`` 里。
    所以第一次听到某个群时只能先用 ``原版群 <gid>`` 占位，用户想改名
    在「修改群资料」里改就行（``wire_gid`` 不会因此丢）。
    """
    wire_gid = (wire_gid or "").strip().lower()
    group = find_by_wire(groups, wire_gid)
    if group is None:
        group = create(groups, name or f"原版群 {wire_gid}")
        group["wire_gid"] = wire_gid
    if member_ip:
        add_members(group, [member_ip])
    return group


def create(
    groups: list[dict],
    name: str,
    members: Iterable[str] = (),
    *,
    notice: str = "",
    intro: str = "",
    searchable: bool = False,
    owner: str = "",
    pwd_owner: str = "",
    pwd_admin: str = "",
    no: str = "",
) -> dict:
    """新建群并**就地**追加到 ``groups``（返回值就是那个 dict）。

    字段**照原版「新建群」对话框**（§2.85 实测 15 个控件）：
    群号码（自动）/群名称/群主密码+确认/管理员密码+确认/群简介/群公告/
    允许其他用户搜索群时搜索到此群。群主与创建时间由这里自动填写。

    ★ 1.8.6：``no`` 可以由对话框直接给（那个只读框用户已经看过/记下了）。
    **群号码只生成一次**，"群标识" ``wire_gid`` 必须从同一个 ``no`` 推出来 ——
    以前这里随机一个、调用方事后又覆盖 ``group["no"]``，于是 ``wire_gid``
    和界面显示的群号脱节。原版是按群号的十六进制认群的（§2.90），
    这种情况下邀请和群消息全被当成"冒充别的群"**静默丢弃**。
    """
    created = now_text()
    no = str(no or "").strip() or new_group_no()
    if not wire_gid_of(no):            # 超出 uint32 的号码写不进报文
        no = new_group_no()
    group = {
        "id": new_group_id(),
        "no": no,
        "name": (name or "").strip() or "新群",
        "members": [],
        "owner": (owner or "").strip(),
        "created_at": created,
        "modified_at": created,
        "modified_by": (owner or "").strip(),
        "intro": (intro or "").strip(),
        "notice": (notice or "").strip(),
        "pwd_owner": pwd_owner or "",
        "pwd_admin": pwd_admin or "",
        "searchable": bool(searchable),
        # ★ 1.8.2：本地建的群**也要有**原版群标识（= 群号码的十六进制）。
        #   没有它这个群既发不出群消息（engine 会以"没有原版群标识"拒绝）、
        #   也邀请不了人（邀请载荷里必须写群标识，§2.90）。
        #   1.8.0~1.8.1 留空 ⇒ 用户建完群发现"发不出消息"，就是这么来的。
        "wire_gid": wire_gid_of(no),
    }
    add_members(group, members)
    groups.append(group)
    return group


def remove(groups: list[dict], group_id: str) -> bool:
    for index, g in enumerate(list(groups)):
        if g.get("id") == group_id:
            groups.pop(index)
            return True
    return False


def add_members(group: dict, ips: Iterable[str]) -> int:
    members = group.setdefault("members", [])
    added = 0
    for ip in ips:
        ip = (ip or "").strip()
        if ip and ip not in members:
            members.append(ip)
            added += 1
    return added


def remove_members(group: dict, ips: Iterable[str]) -> int:
    """把若干 IP 从成员表里摘掉（``0xC8`` 退群通知用），返回摘掉几个。

    只动 ``members``，不碰 ``remote_share_entries`` —— 后者留着也无害：
    清单窗只按 ``members`` 过滤展示，人走了清单自然不显示；万一他退群前
    刚发的共享条目还在，等他重新进群就能直接用，省一次刷新。
    """
    members = group.setdefault("members", [])
    drop = {(ip or "").strip() for ip in ips if (ip or "").strip()}
    if not drop:
        return 0
    keep = [ip for ip in members if ip not in drop]
    removed = len(members) - len(keep)
    if removed:
        group["members"] = keep
    return removed


# --------------------------------------------------------------------------
# 群消息的显示
# --------------------------------------------------------------------------

def group_message_text(sender: str, text: str) -> str:
    """把"谁说的"拼进正文（群里靠这个区分发言人）。

    为什么不塞进 ``Message.peer_name``：那个字段在本项目里的语义是
    "这条会话的对端名"，群会话的对端是**群**，塞发送者名会让聊天记录窗
    里那个会话的名字跟着最后说话的人乱跳。
    """
    sender = (sender or "").strip()
    if not sender:
        return text
    return f"{SENDER_SEP.join((sender, text))}"


#: 发言人前缀的分隔符。**必须和 :func:`group_message_text` 用的是同一份**，
#: 否则 :func:`split_sender` 拆不回来（拆不回来不是崩溃，是消息头退回群名，
#: 表现为"群里所有消息都像是群发的"——只能靠看界面发现）。
SENDER_SEP = ": "


def split_sender(text: str) -> tuple[str, str]:
    """把 :func:`group_message_text` 拼出来的 ``名字: 正文`` 拆回去。

    :return: ``(发言人, 正文)``；没有前缀时返回 ``("", 原文)``。

    为什么要拆：群消息的发言人得显示在**消息头**上。不拆的话消息头只能是
    群名（``研发组 21:12:07``），同一秒里好几个人说话就分不清谁是谁 ——
    用户是拿界面判断"谁说的"，这个必须对。

    只按**第一个** ``": "`` 切：正文里再出现这个组合也归正文。
    """
    head, sep, rest = (text or "").partition(SENDER_SEP)
    if not sep or not head.strip():
        return "", text
    return head.strip(), rest


# --------------------------------------------------------------------------
# 群消息头的「对话」链接（§2.93）
# --------------------------------------------------------------------------

#: 发言人串里"显示部分"与"发送方 IP"的分隔符。用控制字符 U+001F：
#: 主机名/昵称/MAC/IP 里都不可能出现，也不会被 ``": "`` 切断。
WIRE_IP_SEP = "\x1f"


def group_wire_sender(host: str, nick: str, mac: str, ip: str) -> str:
    """把群消息封套里的身份拼成发言人串。

    原版群聊窗那一行是 ``haha(0F0E0D0C0B0A对话) 23:12:34`` ——
    **发言人名字 + MAC**，没有机器名。名字用的是**用户名**（报文 name 段），
    用户没设用户名时原版显示登录名，而报文里那个位置本来就是"用户名或登录名"。

    ★ 1.9.72（§2.226）：以前拼的是 ``HOST(NICK)(MAC``（多一段机器名），
    用户拿原版逐字对比后指出差异。``host`` 参数保留只为兼容调用方。
    """
    host = (host or "").strip()
    nick = (nick or "").strip()
    mac = (mac or "").strip().upper()
    ip = (ip or "").strip()
    if not (nick and mac):
        return nick or host or ip
    # 自己发的消息没有"对话链接"要挂，ip 允许为空（§2.227）
    return f"{nick}({mac}" + (f"{WIRE_IP_SEP}{ip}" if ip else "")


#: 老数据（≤1.9.71）的发言人串：``HOST(NICK)(MAC``，多一段机器名。
_LEGACY_SENDER_RE = re.compile(r"^[^()\s]+\(([^()]+)\)\(([0-9A-Fa-f]{12})$")


def _strip_legacy_host(prefix: str) -> str:
    """把老数据的 ``HOST(NICK)(MAC`` 收敛成 ``NICK(MAC``（显示口径统一）。"""
    m = _LEGACY_SENDER_RE.match(prefix or "")
    if m:
        return f"{m.group(1)}({m.group(2).upper()}"
    return prefix


def parse_wire_sender(sender: str) -> tuple[str, str]:
    """拆回 ``(显示前缀, IP)``；不是本版拼的串就原样返回、IP 为空。"""
    text = (sender or "").strip()
    if WIRE_IP_SEP in text:
        prefix, _, ip = text.partition(WIRE_IP_SEP)
        return _strip_legacy_host(prefix.strip()), ip.strip()
    return _strip_legacy_host(text), ""


#: 群消息落库时的时间戳（单独抽出来，测试可以打桩）
def now() -> float:
    return time.time()
