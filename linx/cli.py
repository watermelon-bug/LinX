"""命令行接口。

官网 2013 RC（2013-03-23）更新原文：

    1、增加通过命令行发送信息、图片、文件接口(feiq.exe msg:*.xml)
    2、增加通过命令行导出好友列表接口(feiq.exe userxml:*.xml)
    3、增加通过命令行发表新日志接口(feiq.exe newzone:*.html)

第三条（飞秋空间日志）**不做** —— 它依赖飞秋官网的服务端，属审计文档里的
C 组。但程序里遇到 ``newzone:`` 会**明确回一句"不支持"**，而不是静静什么都
不干：命令行接口最怕的就是"看起来执行了、其实什么都没发生"。

跨平台没有 ".exe" 这回事，命令统一成::

    linx msg:mail.xml          # 发消息 / 文件 / 图片
    linx userxml:friends.xml   # 导出好友列表

⚠️ **XML 结构是我们自己定的**。原版的解析器在编译后的代码里，字符串资源里
只有上面那三条用法说明、没有 schema，所以没有"照抄原版"这个选项。结构：

.. code-block:: xml

    <linx>
      <!-- to: IP 或用户名（用户名必须在当前在线列表里唯一） -->
      <msg to="192.168.1.5" text="你好"/>
      <msg to="张三" text="看一下这个" file="D:/报表.xlsx"/>
      <msg to="192.168.1.5" image="C:/shots/1.png" text="截图"/>
    </linx>

``file`` / ``image`` 支持用 ``;`` 分隔多个路径。用 XML 而不是 JSON，是为了跟
原版"``*.xml``"的调用习惯对齐 —— 老脚本迁过来只要把前缀那截改掉。

**两条安全线**（都写成了可判定的行为，见 ``tests/test_cli.py``）：

* 收件人解析不出来（IP 打错 / 用户名对不上 / **重名命中多人**）⇒
  **整批一条都不发**。发错人的代价远大于"没发出去"。
* 附件路径不存在 ⇒ 拒绝这一条并报错，不做"静默跳过"。
"""

from __future__ import annotations

import ipaddress
import os
import time
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass
from typing import Callable, Iterable, Optional, Sequence

from .model.peer import Peer

MSG_PREFIX = "msg:"
USERXML_PREFIX = "userxml:"
NEWZONE_PREFIX = "newzone:"

#: 认不出收件人时的等待上限（秒）—— 邻居上线要时间，但也不能无限等
RESOLVE_TIMEOUT = 10.0
#: 发完之后再等一会儿让 TCP 把文件传起来（秒）
LINGER_SECONDS = 6.0
#: 轮询间隔
POLL_SECONDS = 0.5

#: ``newzone:`` 的回复（照原版功能列表的说法，但明确告知不做）
UNSUPPORTED_NEWZONE = (
    "不支持 newzone: 接口 —— 空间日志依赖官网服务端，复刻版不实现该功能。"
)

HELP_TEXT = f"""命令行接口（对应原版 msg:*.xml / userxml:*.xml）：

  linx {MSG_PREFIX}<mail.xml>        发送消息 / 文件 / 图片
  linx {USERXML_PREFIX}<friends.xml> 导出当前在线好友列表

XML 结构：

  <linx>
    <msg to="192.168.1.5" text="你好"/>
    <msg to="张三" text="看一下这个" file="D:/报表.xlsx"/>
    <msg to="192.168.1.5" image="C:/shots/1.png" text="截图"/>
  </linx>

  to    IP 地址，或用户名 / 主机名（必须在在线列表里唯一）
  text  正文；可省略（比如只用 file 发文件）
  file  文件或目录，多个用 ; 分隔
  image 图片，会作为**内嵌图片**发出（对方在聊天框里直接看到图）

常用参数：--port 覆盖端口、--name 覆盖本机用户名、--linger 发完等待秒数。
"""


class CliError(Exception):
    """命令行用法 / 数据错误。``str(exc)`` 直接给用户看。"""


@dataclass(frozen=True)
class CliCommand:
    """从命令行里认出来的一条命令。"""

    kind: str
    """``"msg"`` 或 ``"userxml"``"""

    path: str
    raw: str = ""


@dataclass(frozen=True)
class CliMessage:
    """XML 里的一条 ``<msg>``。"""

    to: str
    text: str = ""
    files: tuple[str, ...] = ()
    images: tuple[str, ...] = ()

    @property
    def empty(self) -> bool:
        return not (self.text or self.files or self.images)


def is_command_token(token: str) -> bool:
    """这个参数是不是命令行接口的前缀参数（argparse 之前要把它摘出去）。"""
    lowered = (token or "").lower()
    return lowered.startswith((MSG_PREFIX, USERXML_PREFIX, NEWZONE_PREFIX))


def parse_argv(argv: Sequence[str]) -> Optional[CliCommand]:
    """从参数里认出 ``msg:`` / ``userxml:``。

    :raises CliError: 用了 ``newzone:``（明确不支持，不能装作没看见）
    """
    for token in argv:
        if not is_command_token(token):
            continue
        lowered = token.lower()
        if lowered.startswith(NEWZONE_PREFIX):
            raise CliError(UNSUPPORTED_NEWZONE)
        if lowered.startswith(MSG_PREFIX):
            return CliCommand(kind="msg", path=token[len(MSG_PREFIX):].strip(), raw=token)
        return CliCommand(
            kind="userxml", path=token[len(USERXML_PREFIX):].strip(), raw=token
        )
    return None


# --------------------------------------------------------------------------
# XML
# --------------------------------------------------------------------------


def _paths(value: Optional[str]) -> tuple[str, ...]:
    """把 ``a;b;c`` 拆成路径元组（也认 ``|``，Windows 路径里不会有这两个）。"""
    if not value:
        return ()
    parts = value.replace("|", ";").split(";")
    return tuple(part.strip() for part in parts if part.strip())


def read_messages(path: str) -> list[CliMessage]:
    """读 ``msg:`` 的 XML，返回要发送的条目。

    **宁可报错也不猜**：没有 ``to`` 的条目直接丢掉（发错人比不发严重），
    整份文件里一条能用的都没有就当错误处理。
    """
    if not path:
        raise CliError(f"{MSG_PREFIX} 后面要跟一个 XML 文件路径")
    if not os.path.isfile(path):
        raise CliError(f"找不到文件:{path}")
    try:
        root = ElementTree.parse(path).getroot()
    except ElementTree.ParseError as exc:
        raise CliError(f"XML 解析失败:{exc}") from exc

    nodes = root.findall(".//msg")
    if root.tag == "msg":
        nodes = [root]

    out: list[CliMessage] = []
    for node in nodes:
        to = (node.get("to") or "").strip()
        if not to:
            continue
        out.append(
            CliMessage(
                to=to,
                text=node.get("text") or "",
                files=_paths(node.get("file")),
                images=_paths(node.get("image")),
            )
        )
    if not out:
        raise CliError("XML 里没有带 to 属性的 <msg> 条目")
    return out


def write_peers(path: str, peers: Iterable[Peer], version: str = "") -> int:
    """把好友列表写成 XML（对应 ``userxml:``），返回写出去的条目数。"""
    if not path:
        raise CliError(f"{USERXML_PREFIX} 后面要跟一个输出文件路径")
    root = ElementTree.Element("linx")
    root.set("version", version)
    root.set("generated", time.strftime("%Y-%m-%d %H:%M:%S"))
    count = 0
    for peer in peers:
        node = ElementTree.SubElement(root, "peer")
        node.set("name", getattr(peer, "name", "") or "")
        node.set("host", getattr(peer, "host", "") or "")
        node.set("ip", getattr(peer, "ip", "") or "")
        node.set("group", getattr(peer, "group", "") or "")
        node.set("signature", getattr(peer, "signature", "") or "")
        count += 1
    tree = ElementTree.ElementTree(root)
    try:
        ElementTree.indent(tree, space="  ")
    except AttributeError:  # pragma: no cover - Python < 3.9 没有 indent
        pass
    folder = os.path.dirname(os.path.abspath(path))
    if folder:
        os.makedirs(folder, exist_ok=True)
    tree.write(path, encoding="utf-8", xml_declaration=True)
    return count


# --------------------------------------------------------------------------
# 收件人解析
# --------------------------------------------------------------------------


def is_ip(spec: str) -> bool:
    try:
        ipaddress.ip_address(spec)
    except ValueError:
        return False
    return True


def resolve_peer(spec: str, peers: Iterable[Peer]) -> Optional[str]:
    """把 ``to`` 解析成 IP 地址；解析不出来（或**重名命中多人**）返回 ``None``。

    重名返回 ``None`` 是刻意的：局域网里叫"张三"的可能不止一个人，
    把一份报表发给同名的另一个人，比"没发出去"严重得多。
    """
    spec = (spec or "").strip()
    if not spec:
        return None
    if is_ip(spec):
        return spec
    lowered = spec.lower()
    hits = {
        peer.ip
        for peer in peers
        if lowered in ((getattr(peer, "name", "") or "").lower(),
                       (getattr(peer, "host", "") or "").lower())
    }
    return hits.pop() if len(hits) == 1 else None


def all_peers(app) -> list[Peer]:
    """当前会话里的全部**在线**好友（按分组遍历并按 IP 去重）。"""
    out: list[Peer] = []
    seen: set[str] = set()
    try:
        groups = app.grouped_peers()
    except Exception:  # noqa: BLE001 - 命令行不该因为取列表失败就崩
        return []
    for _group, peers in groups:
        for peer in peers:
            ip = getattr(peer, "ip", "")
            if ip and ip not in seen:
                seen.add(ip)
                out.append(peer)
    return out


# --------------------------------------------------------------------------
# 执行
# --------------------------------------------------------------------------


class _Log:
    """把消息同时写到 stderr 与调用方给的 logger（默认只写 stderr）。"""

    def __init__(self, logger: Optional[Callable[[str], None]] = None) -> None:
        self._logger = logger

    def __call__(self, text: str) -> None:
        if self._logger is not None:
            self._logger(text)


def _collect_peers(
    peers_of: Callable[[], list[Peer]],
    *,
    timeout: float,
    sleep: Callable[[float], None],
    minimum: int = 1,
) -> list[Peer]:
    """等邻居出现（**导出好友列表也要等**）。

    刚启动时在线列表必然是空的 —— 上线广播发出去、对端回过来都需要时间。
    不等就直接导，得到的是一份"一个好友都没有"的空表（实测踩过）。
    """
    peers = peers_of()
    deadline = time.monotonic() + max(0.0, timeout)
    while len(peers) < minimum and time.monotonic() < deadline:
        sleep(POLL_SECONDS)
        peers = peers_of()
    return peers


def _wait_for_targets(
    messages: Sequence[CliMessage],
    peers_of: Callable[[], list[Peer]],
    *,
    timeout: float,
    sleep: Callable[[float], None],
) -> dict[str, str]:
    """等所有收件人都能解析出来。

    返回 ``{原始 to: ip}``；超时仍未解析出来的收件人**不在**里面（调用方据此
    决定"整批不发"）。
    """
    wanted = list(dict.fromkeys(m.to for m in messages))
    resolved: dict[str, str] = {}
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        peers = peers_of()
        for spec in wanted:
            if spec in resolved:
                continue
            ip = resolve_peer(spec, peers)
            if ip:
                resolved[spec] = ip
        if len(resolved) == len(wanted):
            return resolved
        if time.monotonic() >= deadline:
            return resolved
        sleep(POLL_SECONDS)


def execute(
    app,
    command: CliCommand,
    *,
    version: str = "",
    timeout: float = RESOLVE_TIMEOUT,
    linger: float = LINGER_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    logger: Optional[Callable[[str], None]] = None,
) -> int:
    """对 ``app`` 执行一条命令行命令，返回**进程退出码**。

    退出码：``0`` 成功；``2`` 收件人解析不出来 / 路径不存在（**什么都没发**）；
    ``1`` 用法或数据错误（由 :class:`CliError` 转成，见 :func:`main` 的接线）。

    ⚠️ **先解析齐、再动手**：任何一个收件人对不上就整批不发，并且先把所有
    附件路径验一遍 —— 不能出现"发了三个人才发现第四个名字写错了"。
    """
    log = _Log(logger)

    if command.kind == "userxml":
        peers = _collect_peers(
            lambda: all_peers(app), timeout=timeout, sleep=sleep
        )
        count = write_peers(command.path, peers, version=version)
        log(f"已导出 {count} 个在线好友到 {command.path}")
        return 0

    messages = read_messages(command.path)

    # 1) 附件先验路径 —— 缺文件属于"数据错"，立刻失败，别发一半
    for message in messages:
        for path in message.files + message.images:
            if not os.path.exists(path):
                log(f"找不到附件:{path}（收件人 {message.to}）")
                return 2
        if message.empty:
            log(f"收件人 {message.to} 的 <msg> 既没有 text 也没有文件 / 图片")
            return 2

    # 2) 收件人全部解析出来，否则整批不发
    resolved = _wait_for_targets(
        messages, lambda: all_peers(app), timeout=timeout, sleep=sleep
    )
    missing = [m.to for m in messages if m.to not in resolved]
    if missing:
        log(
            "以下收件人没有解析出唯一 IP，整批未发送:"
            + "、".join(dict.fromkeys(missing))
        )
        return 2

    # 3) 真正发送
    for message in messages:
        ip = resolved[message.to]
        if message.images:
            for path in message.images:
                app.send_image(ip, path)
                log(f"已发送图片 {os.path.basename(path)} → {ip}")
            if message.text and not message.files:
                # 图片自带正文时不再重复发一条纯文本，避免对方收到两条
                continue
            if not message.text:
                continue
        if message.files:
            app.send_files(ip, list(message.files), message.text)
            log(f"已发送 {len(message.files)} 个文件 → {ip}")
        elif message.text:
            app.send_text(ip, message.text)
            log(f"已发送消息 → {ip}")

    if linger > 0:
        # 文件走的是 TCP，发送方注册完还得等对方回连；立刻退出会把传输掐断
        sleep(linger)
    return 0
