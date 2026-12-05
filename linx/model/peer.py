"""对端（好友/在线用户）数据模型。

字段来源：IPMSG 报文的 SenderName / SenderHost，加上飞秋私有扩展。
飞秋在附加段的扩展位里携带登录名、分组名、个性签名等信息（[OBS]）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Optional

from ..protocol.constants import ABSENCE_STATES


@dataclass
class Peer:
    """一个局域网对端。

    唯一性由 ``ip`` 决定（同一台机器可能换了用户名再上线）。
    """

    ip: str
    name: str = ""
    """用户名（报文 SenderName）"""

    host: str = ""
    """主机名（报文 SenderHost）"""

    login_name: str = ""
    """登录名 / Windows 账号（飞秋扩展字段）"""

    group: str = ""
    """所属分组（飞秋扩展字段，默认"我的好友"）"""

    signature: str = ""
    """个性签名"""

    version: str = ""
    """对方客户端版本（飞秋扩展字段）"""

    absence: int = 0
    """状态码，见 constants.ABSENCE_STATES"""

    last_seen: float = field(default_factory=time.time)
    """最后一次收到该对端报文的时间"""

    note: str = ""
    """备注名（本地设置，不参与协议）"""

    locked: bool = False
    """是否锁定置前（飞秋 UI 功能）"""

    @property
    def absence_label(self) -> str:
        # ★ 1.9.79（§2.238）：**调用时才翻译**。absent 文案来自协议常量表，
        #   在导入期 tr() 会被冻成中文（语言要等 settings.json 才定）。
        from ..i18n import tr

        return tr(ABSENCE_STATES.get(self.absence, f"未知({self.absence})"))

    @property
    def display_name(self) -> str:
        """UI 显示名：备注名 → **用户名** → **登录名** → IP。

        ★ 1.8.17（2026-11-11 用户实测原版行为）：对方**设了用户名（昵称）**就
        显示用户名，**没设**就显示**登录名**，两个都没有才退化到 IP。

        为什么不是 ``note or name or ip``：飞秋的 BR_ENTRY 附加段是
        ``用户名 \\0 登录名 \\0 分组名 \\0 状态码``（``_build_entry_extra``），
        一个没设昵称的客户端会给出空的第 1 段 —— 那时 ``name`` 是空的，
        直接退到 IP 就对不上原版了（原版显示的是登录名）。
        """
        return self.note or self.name or self.login_name or self.ip

    @property
    def is_self_like(self) -> bool:
        """粗略判断是否为异常项（缺用户名/主机名）。"""
        return not self.name and not self.host

    def is_stale(self, timeout: float = 180.0) -> bool:
        """超过 timeout 秒没有收到任何报文，视为离线。"""
        return (time.time() - self.last_seen) > timeout

    def touch(self) -> None:
        self.last_seen = time.time()

    def sort_key(self, by: str = "name") -> tuple:
        """排序键。对应飞秋"排序"菜单：用户名/主机名/登录名/组名/IP。"""
        table = {
            "name": self.display_name.lower(),
            "host": (self.host or "").lower(),
            "login": (self.login_name or "").lower(),
            "group": (self.group or "").lower(),
            "ip": _ip_sort_key(self.ip),
        }
        return (table.get(by, ""),)

    def matches(self, keyword: str) -> bool:
        """关键词匹配（飞秋的"搜索"功能）。"""
        if not keyword:
            return True
        k = keyword.lower()
        return any(
            k in (v or "").lower()
            for v in (self.name, self.host, self.login_name, self.group,
                      self.signature, self.note, self.ip)
        )


def _ip_sort_key(ip: str) -> tuple:
    """把 IPv4 转成可比较的数值元组，保证 10.0.0.9 排在 10.0.0.10 前面。"""
    try:
        return tuple(int(p) for p in ip.split("."))
    except ValueError:
        return (999, 999, 999, 999)


@dataclass
class PeerGroup:
    """好友分组（飞秋的"组"概念）。"""

    name: str = "我的好友"
    collapsed: bool = False

    #: 组权限：[OBS] 飞秋支持"隐身对该组成员可见"
    absence_visible: bool = True

    peers: list[Peer] = field(default_factory=list)

    def add(self, peer: Peer) -> None:
        if peer not in self.peers:
            self.peers.append(peer)

    def remove(self, peer: Peer) -> None:
        if peer in self.peers:
            self.peers.remove(peer)
