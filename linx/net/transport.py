"""UDP 传输层：套接字管理、多网卡广播、收发线程。

跨平台要点：
  1. 必须设置 ``SO_REUSEADDR``（Windows 与 POSIX 语义不同，需要分别处理）。
  2. 广播地址需要**逐网卡**计算，否则多网卡机器只能在一个网段被发现。
     对应飞秋菜单里的"增加其他网段好友"——本质就是补发定向单播。
  3. 接收用独立线程 + 队列，避免阻塞 UI。

依赖：``psutil`` 可选。存在时用于枚举网卡与掩码；
不存在时退化为"单播探测法"获取本机地址，功能可用但多网段能力受限。
"""

from __future__ import annotations

import ipaddress
import logging
import os
import queue
import select
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from ..protocol.constants import DEFAULT_PORT

log = logging.getLogger("linx.net.transport")

#: 默认想申请的 UDP 接收缓冲（字节）。
#:
#: 依据 §2.167：对端把一张 260KB 的截图在 **5 毫秒**内喷完，默认 64KB 只
#: 装得下约 97 块。4MB 能装下 ~8000 块（4MB / 512B），够全尺寸图用。
DEFAULT_RCVBUF = 4 << 20

#: 每块图片分块的载荷字节数（与 ``inline_image.CHUNK_SIZE`` 同源，这里只用来
#: 把"字节"换算成"块"写进日志，避免日志里出现难以判断的数字）。
_CHUNK_BYTES = 512

try:  # pragma: no cover - 环境相关
    import psutil  # type: ignore

    _HAS_PSUTIL = True
except Exception:  # pragma: no cover
    psutil = None  # type: ignore
    _HAS_PSUTIL = False


@dataclass(frozen=True)
class Interface:
    """一个本机 IPv4 网卡。"""

    name: str
    ip: str
    netmask: str = "255.255.255.0"

    @property
    def broadcast(self) -> str:
        """该网卡的定向广播地址。"""
        try:
            net = ipaddress.IPv4Network(f"{self.ip}/{self.netmask}", strict=False)
            return str(net.broadcast_address)
        except Exception:
            # 掩码不可用时退化为 C 类 /24 广播
            parts = self.ip.split(".")
            if len(parts) == 4:
                return ".".join(parts[:3] + ["255"])
            return "255.255.255.255"


def list_interfaces() -> list[Interface]:
    """枚举本机所有可用 IPv4 网卡。

    过滤掉回环，但保留其地址供本地回环测试使用（单独返回）。
    """
    result: list[Interface] = []
    if _HAS_PSUTIL:
        for name, addrs in psutil.net_if_addrs().items():  # type: ignore[union-attr]
            for a in addrs:
                if a.family != socket.AF_INET:
                    continue
                if not a.address or a.address.startswith("127."):
                    continue
                result.append(
                    Interface(name=name, ip=a.address, netmask=a.netmask or "255.255.255.0")
                )
        if result:
            return result

    # 退化路径：用 UDP connect 技巧拿到出口地址
    fallback: list[Interface] = []
    for probe in ("8.8.8.8", "223.5.5.5", "1.1.1.1"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect((probe, 53))
                ip = s.getsockname()[0]
                if ip and not ip.startswith("127."):
                    fallback.append(Interface(name="default", ip=ip))
                    break
            finally:
                s.close()
        except Exception:
            continue
    return fallback


def split_target(target: str) -> tuple[str, Optional[int]]:
    """把"额外单播目标"字符串拆成 ``(主机, 端口)``。

    ``"192.168.2.7"`` → ``("192.168.2.7", None)``（None 表示用本端端口）
    ``"192.168.2.7:2425"`` → ``("192.168.2.7", 2425)``
    ``"192.168.2.7:abc"`` → ``("192.168.2.7", None)``（端口非法就忽略端口）
    """
    host, sep, port_text = target.rpartition(":")
    if not sep:
        return target.strip(), None
    try:
        return host.strip(), int(port_text)
    except ValueError:
        return host.strip() or target.strip(), None


# --------------------------------------------------------------------------


def _egress_ip() -> str:
    """取"默认出口"用的本机 IP（UDP connect 不真的发包）。取不到返回空串。"""
    import socket as _socket

    sock = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return str(sock.getsockname()[0])
    except OSError:
        return ""
    finally:
        sock.close()


def _mac_of(addrs) -> str:
    """从 psutil 的一组地址里挑出 12 位 MAC；没有就返回空串。"""
    link = getattr(psutil, "AF_LINK", None)
    for a in addrs:
        if link is not None and a.family != link:
            continue
        mac = "".join(c for c in (a.address or "") if c.isalnum()).upper()
        if len(mac) == 12 and mac != "0" * 12:
            return mac
    return ""


#: 虚拟网卡的名称特征。**必须先判虚拟**：Windows 的 `vEthernet (WLAN)`
#: 同时含 "wlan"，先判无线就会把 Hyper-V 虚拟网卡当成无线网卡。
_VIRTUAL_HINTS = (
    "vethernet", "hyper-v", "vmware", "virtualbox", "vbox", "virtual",
    "docker", "veth", "virbr", "br-", "tap", "tun", "wsl", "loopback",
    "npcap", "zerotier", "tailscale", "wireguard", "utun", "ppp",
    "bluetooth", "蓝牙", "拨号", "vpn", "pseudo",
)

#: 无线网卡特征（中文 Windows 叫「WLAN」/「无线网络连接」，英文是 Wi-Fi/Wireless）
_WIFI_HINTS = ("wi-fi", "wifi", "wlan", "wireless", "802.11", "无线", "airport")

#: 分类 → 优先级。有线最优先，其次无线，最后才用虚拟网卡。
_KIND_RANK = {"wired": 0, "wifi": 1, "virtual": 2}

_macos_port_cache: Optional[dict[str, str]] = None


def _sysfs_kind(name: str) -> Optional[str]:
    """Linux：从 /sys/class/net 读网卡类型；非 Linux 返回 None。

    * 存在 ``wireless`` 目录 ⇒ 无线；
    * 没有 ``device`` 链接 ⇒ 不是物理设备（veth / bridge / tun / docker0 …）；
    * 其余 ⇒ 有线。
    """
    base = os.path.join("/sys/class/net", name)
    if not os.path.isdir(base):
        return None
    if os.path.exists(os.path.join(base, "wireless")):
        return "wifi"
    if not os.path.exists(os.path.join(base, "device")):
        return "virtual"
    return "wired"


def _macos_port_map() -> dict[str, str]:
    """macOS：``networksetup -listallhardwareports`` 的 设备→端口名 映射。

    macOS 上 ``en0`` 可能是 Wi-Fi 也可能是有线（取决于机型），只能靠它区分。
    """
    global _macos_port_cache
    if _macos_port_cache is not None:
        return _macos_port_cache
    mapping: dict[str, str] = {}
    if sys.platform == "darwin":
        try:
            out = subprocess.run(
                ["networksetup", "-listallhardwareports"],
                capture_output=True, text=True, timeout=3,
            ).stdout
            port = ""
            for line in out.splitlines():
                if line.startswith("Hardware Port:"):
                    port = line.split(":", 1)[1].strip()
                elif line.startswith("Device:"):
                    dev = line.split(":", 1)[1].strip()
                    if dev:
                        mapping[dev] = port
        except (OSError, subprocess.SubprocessError):
            pass
    _macos_port_cache = mapping
    return mapping


def _macos_kind(name: str) -> Optional[str]:
    port = _macos_port_map().get(name)
    if not port:
        return None
    low = port.lower()
    if "wi-fi" in low or "airport" in low:
        return "wifi"
    if any(k in low for k in ("ethernet", "lan", "thunderbolt", "usb")):
        return "wired"
    return None


def iface_kind(name: str) -> str:
    """把网卡名归类成 ``wired`` / ``wifi`` / ``virtual``。

    判据顺序：Linux sysfs → macOS networksetup → 名称特征（Windows 靠它，
    psutil 在 Windows 上给的是"以太网 / WLAN / vEthernet (...)"这类友好名）。
    """
    kind = _sysfs_kind(name)
    if kind:
        return kind
    kind = _macos_kind(name)
    if kind:
        return kind
    low = name.lower()
    if any(k in low for k in _VIRTUAL_HINTS):
        return "virtual"
    if any(k in low for k in _WIFI_HINTS):
        return "wifi"
    return "wired"


def mac_candidates() -> list[tuple[int, int, str, str]]:
    """按优先级列出可用的 (级别, 是否出口, 名字, MAC)。

    **"可用"的定义**：网卡 up，且有一个"真的连上了"的 IPv4 ——
    ``169.254.x.x`` 是没拿到 DHCP 的链路本地地址（网线没插 / 没连热点），
    这种网卡不算可用，必须跳到下一优先级。这正是用户要的语义：
    有线没插网线 → 用无线；无线也没连 → 才退到虚拟网卡。
    """
    if not _HAS_PSUTIL:
        return []
    egress = _egress_ip()
    try:
        addrs_map = psutil.net_if_addrs()          # type: ignore[union-attr]
        stats = psutil.net_if_stats()              # type: ignore[union-attr]
    except Exception:                              # noqa: BLE001 - 取不到就当没有
        return []
    out: list[tuple[int, int, str, str]] = []
    for name, addrs in addrs_map.items():
        st = stats.get(name)
        if st is not None and not st.isup:
            continue
        v4 = [
            a.address for a in addrs
            if a.family == socket.AF_INET and a.address
            and not str(a.address).startswith(("127.", "169.254."))
        ]
        if not v4:
            continue                               # 没插线 / 没连热点
        mac = _mac_of(addrs)
        if not mac:
            continue
        out.append((_KIND_RANK[iface_kind(name)], 0 if egress in v4 else 1,
                    name.lower(), mac))
    out.sort()
    return out


def primary_mac() -> str:
    """取本机主网卡的 MAC，返回 12 位大写十六进制（无分隔符）。

    用途：填充飞秋 Ver 段里的网卡标识
    （实测原版发的是 ``1_lbt6_0#128#<MAC>#0#0#0#4000#9``）。

    ★★ 1.9.97（§2.263）：飞秋拿 MAC 当**身份锚点**（FeiqCfg 原话「mac 地址与
    用户名双向绑定」）。旧实现取"第一个有 IPv4 的网卡"，多网卡实体机上枚举
    顺序不稳，Ver 段里的 MAC 会跳 —— 用户现场实测同一 IP 在飞秋缓存里躺着
    三条不同 MAC 的记录，飞秋因此要求公钥验证（``0x72``）并拒绝投递消息。

    现在的选择顺序（用户 2026-12-10 指定）：

    1. **物理有线网卡**（且真的连着：有非 169.254 的 IPv4）；
    2. 没有、或网线没插 → **无线网卡**（且连着热点）；
    3. 再没有 → **虚拟网卡**；
    4. 全都没有 → ``uuid.getnode()`` 兜底。

    同级内优先"默认出口 IP 所属的那块"，再按名字排序 —— 保证同一台机器
    每次算出来一样。
    """
    cands = mac_candidates()
    if cands:
        return cands[0][3]
    try:  # 兜底：uuid.getnode() 在拿不到 MAC 时会返回随机值，但格式仍是 12 位
        import uuid

        return f"{uuid.getnode():012X}"
    except Exception:  # pragma: no cover
        return ""


def group_identity_mac() -> str:
    """群消息用的身份串（12 位大写十六进制）。

    ★ **必须与 :func:`primary_mac` 不同。**

    原版飞秋收到群消息后，会把"Ver 段里的 MAC == 自己 MAC"的报文当成自己的
    回声直接丢掉（组播发送 + 回环，它必须这么做）。如果我们的身份串和原版
    相同（同机联调时实测就是相同：两边都算出 ``A1B2C3D4E5F6``），
    我们发的群消息原版一条都看不见 —— 现象是"协议全对，对方就是没反应"，
    极难定位。2026-11 实测踩过一次。

    做法：把首字节的"本地管理地址"位（IEEE 802 的 locally administered bit）
    置 1。既稳定（每次算出来一样）、又不与任何真实网卡冲突。
    ``D4AB614BCD04`` → ``D6AB614BCD04``。
    """
    mac = primary_mac()
    if len(mac) != 12:
        return "020000000000"
    try:
        head = int(mac[:2], 16) | 0x02
    except ValueError:  # pragma: no cover - primary_mac 保证是十六进制
        return "020000000000"
    return "%02X%s" % (head, mac[2:])


# --------------------------------------------------------------------------
# UDP 接收缓冲（跨平台，§2.167 的根因就是这里没设）
# --------------------------------------------------------------------------


def parse_size(text: str) -> int:
    """把 ``4M`` / ``512K`` / ``1048576`` 这类写法换成字节数；认不出返回 0。

    环境变量给人手改，允许带单位 —— 让用户去数零是自找麻烦。
    """
    raw = (text or "").strip().lower().replace("_", "")
    if not raw:
        return 0
    mult = 1
    if raw.endswith(("k", "kb")):
        mult, raw = 1 << 10, raw.rstrip("b").rstrip("k")
    elif raw.endswith(("m", "mb")):
        mult, raw = 1 << 20, raw.rstrip("b").rstrip("m")
    elif raw.endswith(("g", "gb")):
        mult, raw = 1 << 30, raw.rstrip("b").rstrip("g")
    try:
        value = int(float(raw) * mult)
    except ValueError:
        return 0
    return value if value > 0 else 0


def want_recv_buffer() -> int:
    """本次要申请多大的 UDP 接收缓冲（字节）。

    ``LINX_UDP_RCVBUF`` 优先于默认值。留这个旋钮是因为"够不够"取决于对端
    有多猛：VPN / 慢网卡上 512KB 可能就够，而 4K 截图 + 对端千兆突发时
    4MB 都可能不够。出问题时能让用户先调参数，不必等我改代码重打包。
    """
    env = os.environ.get("LINX_UDP_RCVBUF")
    if env:
        value = parse_size(env)
        if value:
            return value
        log.warning("LINX_UDP_RCVBUF=%r 认不出，沿用默认 %d 字节", env, DEFAULT_RCVBUF)
    return DEFAULT_RCVBUF


def linux_rmem_max() -> int:
    """Linux 的 ``net.core.rmem_max``（字节）；非 Linux 或读不到返回 0。

    ★ 这条是**跨平台差异的根**：Linux 上 ``SO_RCVBUF`` 会被这个上限**静默
    截断**（默认 212992 = 208KB），申请 4MB 实际只给一半左右。Windows 没有
    这个上限，所以同一份代码在 Windows 上 393 块能收齐、在 Linux 上仍会丢。
    """
    try:
        with open("/proc/sys/net/core/rmem_max", "r", encoding="ascii") as fp:
            return int(fp.read().strip())
    except (OSError, ValueError):
        return 0


def _fmt_kb(value: int) -> str:
    if value <= 0:
        return "?"
    if value >= 1 << 20:
        return f"{value / (1 << 20):.1f}MB"
    return f"{value / (1 << 10):.0f}KB"


def apply_recv_buffer(
    sock: socket.socket, want: int = 0, label: str = ""
) -> int:
    """给套接字设接收缓冲，返回**内核回读值**（0 = 没设上）。

    顺序：Linux 先试 ``SO_RCVBUFFORCE``（可越过 ``rmem_max``，需 CAP_NET_ADMIN），
    不行再退 ``SO_RCVBUF``；其他平台只有 ``SO_RCVBUF``。

    ★ ``getsockopt`` 回读的是**设进去的值**（Linux 还回读双倍值），**不是**内核
      实际分配的量 —— 它只能证明"设置被内核接受了"，不能证明"够用"。
      别拿它当验证，§2.166 已经因为这条误判过一次。
    """
    want = want or DEFAULT_RCVBUF
    for name in ("SO_RCVBUFFORCE", "SO_RCVBUF"):
        opt = getattr(socket, name, None)
        if opt is None:
            continue
        try:
            sock.setsockopt(socket.SOL_SOCKET, opt, want)
        except OSError as exc:
            # 没权限（Linux 非 root）或平台不支持：换下一个，别中断
            log.debug("%s 设 %s=%d 失败：%s", label or "socket", name, want, exc)
            continue
        try:
            got = sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
        except OSError:
            got = 0
        log.debug(
            "%s 接收缓冲：请求 %s，回读 %s（%s）",
            label or "socket", _fmt_kb(want), _fmt_kb(got), name,
        )
        return got
    log.warning("%s 设不上接收缓冲（请求 %s）", label or "socket", _fmt_kb(want))
    return 0


def describe_recv_buffer(want: int, got: int, label: str) -> str:
    """把"申请了多少 / 回读多少 / 能不能装下一张图"拼成一句人话（进启动日志）。"""
    blocks = got // _CHUNK_BYTES if got > 0 else 0
    text = (
        f"{label}接收缓冲：请求 {_fmt_kb(want)}，回读 {_fmt_kb(got)}"
        f"（约能装 {blocks} 块）"
    )
    rmax = linux_rmem_max()
    if rmax and got and got < want // 4:
        text += (
            f" —— ⚠ Linux 内核上限 net.core.rmem_max={_fmt_kb(rmax)} 把请求截掉了，"
            "超大图仍可能丢块。放行办法：sudo sysctl -w "
            f"net.core.rmem_max={want}（或调小 LINX_UDP_RCVBUF 让两边一致）"
        )
    elif got <= 0:
        text += " —— ⚠ 没设上，接收大图会随机丢块（§2.167）"
    return text


# --------------------------------------------------------------------------


class UdpTransport:
    """UDP 传输通道。

    职责边界：只负责"把字节发出去 / 收进来"，不理解协议语义。
    """

    def __init__(
        self,
        bind_ip: str = "",
        port: int = DEFAULT_PORT,
        on_datagram: Optional[Callable[[bytes, tuple[str, int]], None]] = None,
        enable_multicast: bool = False,
        multicast_group: str = "224.0.0.1",
        group_channels: Iterable[str] = (),
        group_port: Optional[int] = None,
    ) -> None:
        self.port = port
        #: 群通道的端口。默认与主端口相同（原版就是一个「自定义端口」管两边）；
        #: 单机联调时才需要分开：原版占着 2425，我们的主端口只能另取一个，
        #: 但**组播报文只发到 2425**，不绑 2425 就一条也收不到。
        self.group_port = group_port or port
        self.on_datagram = on_datagram
        #: ★ 1.9.63（§2.217）：指定网卡地址（空 = 自动）。钉住后只从这块网卡收发。
        self.bind_ip = str(bind_ip or "").strip()
        self.enable_multicast = enable_multicast
        self.multicast_group = multicast_group
        #: 额外要加入的组播组（群消息通道 ``226.81.9.8``）。
        #:
        #: 与发现用的 ``224.0.0.1`` 是**两条独立通道**：前者是原版飞秋群消息
        #: 专用的，与 ``enable_multicast``（发现用组播）无关 —— 关掉发现组播
        #: 也不应该丢群消息。所以这里不放在那个开关后面。
        self.group_channels: list[str] = [g for g in group_channels if g]

        self._sock: Optional[socket.socket] = None
        self._rx_thread: Optional[threading.Thread] = None
        self._running = threading.Event()
        self._interfaces: list[Interface] = []

        #: 群消息专用套接字（每个网卡一个），见 :meth:`_open_group_sockets`。
        #:
        #: 为什么要**另开**而不是复用主套接字：主套接字绑的是 ``("", 2425)``，
        #: 同机跑着原版飞秋时它独占 2425，我们连 bind 都过不去（WinError 10013）。
        #: 而 ``bind((192.168.1.17, 2425))`` + ``SO_REUSEADDR`` 能成功并照常收到
        #: 组播（2026-11-05 实测）。所以群通道走自己的一组套接字，
        #: 与"能不能绑上 2425 主力端口"解耦。
        self._group_socks: list[tuple[socket.socket, str]] = []

        #: 群套接字开不起来时的原因（给上层写日志用，不静默）。
        self.group_socket_errors: list[str] = []

        #: 额外单播目标（对应飞秋"增加其他网段好友"）
        self._extra_targets: set[str] = set()

        self._stats = {"sent": 0, "recv": 0, "send_errors": 0, "recv_errors": 0}
        self._stats_lock = threading.Lock()
        #: 自身发出去的回包过滤计数（防止收到自己广播造成的回环噪声）
        self._dropped_self = 0

        #: 出站抓包钩子 ``(data, target, port, kind)``，默认 ``None`` = 零开销。
        #:
        #: ★ 1.9.45（§2.194）：为什么非要挂在**这一层**。取证要的是"**真正发出去**的
        #: 每一个数据报"，而业务层拼好字节不等于发出去了 —— 发送缓冲打满时
        #: ``sendto`` 会直接抛 ``OSError``（§2.165 就踩过）；而且
        #: :meth:`broadcast` / :meth:`send_multicast` 会从**同一份** ``data``
        #: 派生出多个数据报（逐网卡各一份），目标端口在业务层根本看不到。
        #: 只有这里能逐份拿到 ``(字节, 目标, 端口, 单播/组播)``。
        self.on_send: Optional[
            Callable[[bytes, str, int, str], None]
        ] = None

    # ---------------- 生命周期 ----------------

    def start(self) -> None:
        """打开套接字并启动接收线程。"""
        if self._sock is not None:
            return

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # 跨平台复用设置：
        #   Windows 上 SO_REUSEADDR 允许"抢端口"，会与同机其他 IPMSG 客户端
        #   冲突，因此 Windows 下关闭，POSIX 下打开以支持快速重启。
        if not sys.platform.startswith("win"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        # 4MB：一张全屏截图的分块（约 260KB）原版是 5 毫秒喷完的，1MB 够用但
        # 大图（1000+ 块）会把 1MB 也塞爆 —— 直接给足（§2.167 的实测依据）。
        #
        # ★ 1.9.29（§2.169）：不再写死。``LINX_UDP_RCVBUF`` 可覆盖；Linux 会先
        #   试 ``SO_RCVBUFFORCE``（越过 rmem_max），并把**回读值**打进日志。
        #   以前这里是静默 setsockopt —— 设不上、被内核截断，日志一个字都没有，
        #   于是"在我这儿好好的、在你那儿丢块"完全无法自查。
        want = want_recv_buffer()
        main_got = apply_recv_buffer(sock, want, "主套接字")
        log.info(describe_recv_buffer(want, main_got, "主套接字"))
        # ★ 1.9.63（§2.217）：钉住的地址如果**本机已经不存在**（拔了网卡、
        #   换了网段），必须提前丢掉 —— 直接 bind 一个不属于本机的地址会
        #   抛 OSError，程序根本起不来。回环地址允许（list_interfaces 不含它）。
        bind_addr = self.bind_ip or ""
        if bind_addr and bind_addr not in ("127.0.0.1", "localhost"):
            known = {i.ip for i in list_interfaces()}
            if bind_addr not in known:
                log.warning(
                    "指定的网卡地址 %s 不在本机网卡列表里，本次按自动处理", bind_addr
                )
                bind_addr = ""
                self.bind_ip = ""
        try:
            sock.bind((bind_addr, self.port))
        except OSError:
            if bind_addr:
                # ★ 1.9.63（§2.217）：钉住的网卡绑不上（已断开 / 虚拟网卡不可用 /
                #   10049 无效地址）⇒ **不能因此起不来**，退回 0.0.0.0。
                log.warning("绑定网卡地址 %s 失败，改用 0.0.0.0 继续", bind_addr)
                bind_addr = ""
                self.bind_ip = ""
                try:
                    sock.bind(("", self.port))
                except OSError:
                    sock.close()
                    raise
            else:
                # 端口被占用（例如本机已运行飞秋/飞鸽）：抛出以便上层提示用户。
                sock.close()
                raise

        self._sock = sock
        self._interfaces = list_interfaces()
        if self.bind_ip:
            # ★ 1.9.63（§2.217）：指定了网卡就**只保留它** —— 广播、组播、
            #   各网卡套接字全都跟着这份列表走，一次筛干净最省事。
            #   回环不在 list_interfaces 里：这时保留原列表（回环不能广播，
            #   但"我是谁"仍然是钉住的那个地址）。
            chosen = [i for i in self._interfaces if i.ip == self.bind_ip]
            if chosen:
                self._interfaces = chosen

        if self.enable_multicast:
            self._join_multicast(sock)
        if self.group_channels:
            self._open_group_sockets()

        self._running.set()
        self._rx_thread = threading.Thread(
            target=self._receive_loop, name="linx-udp-rx", daemon=True
        )
        self._rx_thread.start()

    def stop(self) -> None:
        self._running.clear()
        for s, _ip in self._group_socks:
            try:
                s.close()
            except Exception:
                pass
        self._group_socks.clear()
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None

    @property
    def is_running(self) -> bool:
        return self._running.is_set()

    @property
    def interfaces(self) -> list[Interface]:
        return list(self._interfaces)

    @property
    def stats(self) -> dict[str, int]:
        with self._stats_lock:
            return dict(self._stats)

    # ---------------- 组播 ----------------

    def _join_multicast(self, sock: socket.socket) -> None:
        self._join_group(sock, self.multicast_group)
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 4)
        except OSError:
            # 组播不可用不影响主流程（广播已经能覆盖绝大多数场景）
            pass

    def _open_group_sockets(self) -> None:
        """给每个群聊组播组、每块网卡各开一个套接字。

        三条实测出来的硬约束：

        1. **必须逐个网卡开**。``IP_ADD_MEMBERSHIP`` 用 ``INADDR_ANY`` 只加到默认
           出口网卡，Hyper-V/WSL 那些接口一条群消息也收不到（§2.89 ①）。
        2. **绑具体网卡地址而不是 ``0.0.0.0``**。原版飞秋在跑时它独占
           ``0.0.0.0:2425``，我们绑 ``0.0.0.0`` 会拿到 ``WinError 10013``；
           绑 ``(192.168.1.17, 2425)`` + ``SO_REUSEADDR`` 才能过（2026-11-05 实测）。
        3. ``IP_MULTICAST_IF`` 也要逐套接字设，否则发包只从默认网卡出去。
        """
        self.group_socket_errors = []
        want = want_recv_buffer()
        got_list: list[int] = []
        for channel in self.group_channels:
            for iface in self._interfaces or [Interface("default", "0.0.0.0")]:
                ip = iface.ip
                if not ip or ip.startswith("127.") or ip.startswith("169.254."):
                    # 回环与链路本地地址加组播会报 10049，直接跳过
                    continue
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    # ★★ 1.9.27（§2.167）：**这个缓冲是决定性的，删了就等于随机收不全**。
                    #
                    #   绑 ``(具体网卡IP, 2425)`` 的套接字会比主套接字 ``(0.0.0.0, 2425)``
                    #   更"精确"，Windows 把发往该 IP 的**单播**全部投给这里（实测：
                    #   主套接字 0 包、这里 97 包）。所以对端发来的图片分块、文本消息
                    #   实际都是这里收的。
                    #
                    #   而不设缓冲 = 默认 64KB。原版发一张 393 块的截图是在 **5 毫秒**
                    #   内喷完（实测 7.5 万包/秒），64KB 只装得下约 97 块，其余被内核
                    #   **静默丢弃**（Windows 的 ``netstat -s`` 不计这种丢弃，看起来
                    #   "接收错误 = 0"，极具迷惑性）。
                    #
                    #   实测对照（``tools/_rcvbuf_lab.py``）：
                    #     64KB → 393 块只活下来 97 块；
                    #     4MB  → 393 块全部收下。
                    #
                    #   1.9.29 起走 :func:`apply_recv_buffer`：Linux 先试
                    #   ``SO_RCVBUFFORCE``、回读值进日志、``LINX_UDP_RCVBUF`` 可调。
                    got_list.append(apply_recv_buffer(s, want, f"群通道({ip})"))
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
                    s.bind((ip, self.group_port))
                    mreq = socket.inet_aton(channel) + socket.inet_aton(ip)
                    s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                    s.setsockopt(
                        socket.IPPROTO_IP,
                        socket.IP_MULTICAST_IF,
                        socket.inet_aton(ip),
                    )
                    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 4)
                except OSError as exc:
                    self.group_socket_errors.append(f"{ip}@{channel}: {exc}")
                    s.close()
                    continue
                self._group_socks.append((s, ip))
        if self.group_channels and not self._group_socks:
            self.group_socket_errors.append(
                f"群通道 {', '.join(self.group_channels)} 一个网卡都没绑上"
            )
        # 每个网卡都设了同样的值，日志里只报"最小/最大 + 个数"，避免刷屏。
        # **最小**那个才有意义：任何一个网卡的缓冲不够，走那块网卡的图就会丢块。
        if got_list:
            lo, hi = min(got_list), max(got_list)
            log.info(
                "群通道套接字 %d 个，接收缓冲回读 最小 %s / 最大 %s（请求 %s）",
                len(got_list), _fmt_kb(lo), _fmt_kb(hi), _fmt_kb(want),
            )
            if lo < want // 4:
                log.warning(describe_recv_buffer(want, lo, "群通道(最小)"))

    def send_multicast(
        self, data: bytes, group_addr: str, port: Optional[int] = None
    ) -> int:
        """往组播组发一份，返回成功发出的份数。

        逐网卡各发一份（每个套接字的 ``IP_MULTICAST_IF`` 不同）——
        与 :meth:`broadcast` 逐网卡发定向广播是同一个理由：多网卡机器
        只从默认网卡发，别的网段就看不见。
        """
        targets = [s for s, _ip in self._group_socks] or (
            [self._sock] if self._sock is not None else []
        )
        ok = 0
        for s in targets:
            try:
                s.sendto(data, (group_addr, port or self.group_port))
                ok += 1
                self._notify_sent(
                    data, group_addr, port or self.group_port, "mcast"
                )
            except OSError:
                with self._stats_lock:
                    self._stats["send_errors"] += 1
        if ok:
            with self._stats_lock:
                self._stats["sent"] += ok
        return ok

    def _join_group(self, sock: socket.socket, group_addr: str) -> None:
        """加入一个组播组（逐网卡尝试，失败静默跳过）。"""
        try:
            group = socket.inet_aton(group_addr)
            has_psutil = _HAS_PSUTIL
            targets = self._interfaces or [Interface("default", "0.0.0.0")]
            for iface in targets:
                try:
                    if has_psutil and iface.ip != "0.0.0.0":
                        mreq = group + socket.inet_aton(iface.ip)
                        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                    else:
                        sock.setsockopt(
                            socket.IPPROTO_IP,
                            socket.IP_ADD_MEMBERSHIP,
                            group + socket.inet_aton("0.0.0.0"),
                        )
                except OSError:
                    continue
        except OSError:
            pass

    # ---------------- 发送 ----------------

    def send(self, data: bytes, target: str, port: Optional[int] = None) -> bool:
        """向指定地址单播发送。"""
        sock = self._sock
        if sock is None:
            return False
        try:
            sock.sendto(data, (target, port or self.port))
            with self._stats_lock:
                self._stats["sent"] += 1
            self._notify_sent(data, target, port or self.port, "uni")
            return True
        except OSError:
            with self._stats_lock:
                self._stats["send_errors"] += 1
            return False

    def _notify_sent(self, data: bytes, target: str, port: int, kind: str) -> None:
        """**成功** ``sendto`` 之后回调 :attr:`on_send`（诊断用，见 §2.194）。

        只在真的发出去之后调用：发失败的数据报对端根本没看见，把它算进
        "我们发了什么"会让取证结论跑偏。
        """
        hook = self.on_send
        if hook is None:
            return
        try:
            hook(data, target, int(port), kind)
        except Exception:               # noqa: BLE001 - 取证异常绝不能影响发送
            log.exception("出站抓包钩子异常（已忽略）")

    def broadcast(self, data: bytes, targets: Optional[Iterable[str]] = None) -> int:
        """广播发送，返回成功发出的目标数。

        发送目标集合：
          - 全局广播 255.255.255.255（覆盖同网段绝大多数场景）
          - 每个网卡的定向广播（跨网段路由更友好）
          - 用户手工追加的其他网段地址（单播，见 :meth:`add_target`）
          - 可选组播组地址

        说明：向同一主机重复发送是正常且必要的——不同系统的广播过滤
        策略差异很大（有的丢弃 255.255.255.255，有的只接受子网广播），
        多路冗余是 IPMSG 客户端互相发现的标准做法。
        """
        destinations: set[str] = set()
        destinations.add("255.255.255.255")

        for iface in (targets if targets is not None else None) or [
            i.broadcast for i in self._interfaces
        ]:
            destinations.add(iface)

        if self.enable_multicast:
            destinations.add(self.multicast_group)

        ok = 0
        for dest in sorted(destinations):
            if self.send(data, dest):
                ok += 1

        # 额外单播目标走单独一趟：它们允许带端口（`ip:port`）。
        # 同机联调（本客户端与原版飞秋共用一台机器、端口不同）就靠这个，
        # 飞秋的"增加其他网段好友"同样受益。
        for target in sorted(self._extra_targets):
            host, port = split_target(target)
            if host and self.send(data, host, port):
                ok += 1
        return ok

    def add_target(self, address: str) -> None:
        """追加一个跨网段单播目标（飞秋"增加其他网段好友"）。

        支持两种写法：

          * ``192.168.2.7``        —— 用本端端口
          * ``192.168.2.7:2425``   —— 指定端口（对端端口与本端不同时必须写）
        """
        addr = address.strip()
        if addr:
            self._extra_targets.add(addr)

    def remove_target(self, address: str) -> None:
        self._extra_targets.discard(address.strip())

    @property
    def extra_targets(self) -> set[str]:
        return set(self._extra_targets)

    # ---------------- 接收 ----------------

    def _receive_loop(self) -> None:
        sock = self._sock
        if sock is None:
            return
        # 主套接字 + 群通道套接字一起 select：群通道是独立套接字（见
        # _open_group_sockets），只靠主套接字那段 recvfrom 收不到群消息。
        watch = [sock] + [s for s, _ip in self._group_socks]
        while self._running.is_set():
            try:
                ready, _, _ = select.select(watch, [], [], 0.5)
            except (OSError, ValueError):
                break
            for cur in ready:
                try:
                    data, addr = cur.recvfrom(1 << 16)
                except OSError:
                    # 套接字被关闭，正常退出
                    return
                if not data:
                    continue
                # 过滤自己发出的广播回环：本机发出的广播通常会被自己收到，
                # 由上层根据发送者信息判断是否是自己（IP + 主机名）。
                with self._stats_lock:
                    self._stats["recv"] += 1
                if self.on_datagram is not None:
                    try:
                        self.on_datagram(data, (addr[0], addr[1]))
                    except Exception:
                        with self._stats_lock:
                            self._stats["recv_errors"] += 1

    def drain(self, timeout: float = 0.0) -> list[tuple[bytes, tuple[str, int]]]:
        """同步收取若干报文（供测试与无 UI 场景使用）。"""
        out: list[tuple[bytes, tuple[str, int]]] = []
        sock = self._sock
        if sock is None:
            return out
        deadline = time.time() + timeout
        sock.settimeout(max(0.01, timeout))
        try:
            while time.time() < deadline:
                try:
                    data, addr = sock.recvfrom(1 << 16)
                except socket.timeout:
                    break
                except OSError:
                    break
                out.append((data, (addr[0], addr[1])))
                if timeout <= 0:
                    break
        finally:
            try:
                sock.settimeout(None)
            except OSError:
                pass
        return out


class DatagramDispatchQueue:
    """把接收回调转成队列，便于在非线程环境中消费。"""

    def __init__(self) -> None:
        self.queue: "queue.Queue[tuple[bytes, tuple[str, int]]]" = queue.Queue()

    def __call__(self, data: bytes, addr: tuple[str, int]) -> None:
        self.queue.put((data, addr))

    def get_nowait(self) -> Optional[tuple[bytes, tuple[str, int]]]:
        try:
            return self.queue.get_nowait()
        except queue.Empty:
            return None
