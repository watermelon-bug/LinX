"""TCP 文件 / 文件夹传输。

协议流程（官方规范 [SPEC] + 飞秋实测行为 [OBS]）：

  发送方                                          接收方
  ────────────────────────────────────────────────────────────────
  1. UDP: SENDMSG | FILEATTACHOPT
     附加段 = 消息 \\0 文件清单
     （同时在 TCP 端口上监听）                  ──▶ 2. 弹窗询问用户
  5. accept 后**先 recv 请求报文**              ◀── 3. 主动 connect 到发送方
                                                     TCP 端口
                                                4. 立刻在 TCP 上发一条完整
                                                   IPMSG 请求报文，附加段 =
                                                   <报文号>:<文件号>:<偏移>
                                                   （三个值都是十六进制）
  6. 由请求里的 <文件号> 定位要发的文件
  7. 推送数据                                   ──▶ 8. 写入文件，完成

  ★ 第 4 步不能省。飞秋和独立实现（``compilelife/feiq``）的发送侧都是
    "accept 之后第一件事就 recv 请求报文"，收不到会一直阻塞 ——
    这正是"文件邀约能收到、文件却永远传不完"的根因。
    UDP 的 ``GETFILEDATA`` 只是通知，真正的定位靠 TCP 上这条请求报文。

  本实现两条路都支持：收到 UDP 请求就入队；**队列为空时再去读 TCP 请求**。
  这样"只发 UDP 的客户端"不会白白多等一个读超时，"只发 TCP 的客户端"
  （飞秋）也能正常取到文件。

  文件夹：**一条连接、一条"清单流"**（不是逐文件协商！）。发送方在
          GETDIRFILES 的 TCP 连接上吐出"头部 + 逐条条目 + 紧跟文件内容"的
          自描述字节流，接收方落成 ``<目录名>.part`` 再解包成目录树 ——
          格式与实测见 :mod:`linx.protocol.dirpack`。
          原先这里按规范写的"先 GETDIRFILES 拿清单，再对每个子文件重复 3~8"
          与原版的实际行为不符（原版一个来回就发完了）。

实现要点：
  - 每个文件一条 TCP 连接（规范如此，不做多路复用），实现简单且天然支持续传起点；
  - 发送侧用"每对端一个请求队列"来把收到的连接与 GETFILEDATA 请求配对，
    这是 IPMSG 客户端的通用做法；
  - 接收侧先写临时文件，校验长度后再原子改名，避免中断留下半个文件。

限速（对应原版「文件传送监视」窗里的「限速值 / 应用限速值」）：

  - **只限发送** —— 原版那个提示写的正是"发送文件网速限制"，接收侧没有对应
    控件，所以复刻版也不自作主张给接收加限速；
  - 参数语义照抄原版：**0 = 不限制，值越大速度越小**（范围 0~10000），
    见 :data:`LIMIT_RANGE`；
  - 换算与实现见 :class:`_Throttle`（那里记了两个必须避开的坑）。
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

from ..model.message import Direction, TransferState, TransferTask
from ..protocol import dirpack
from ..protocol import packet as pkt
from ..protocol.attachment import Attachment
from ..protocol.constants import (
    TRANSFER_CHUNK_BYTES,
    FileType,
    command_name,
)

log = logging.getLogger("linx.transfer")

#: TCP 请求报文的读取超时（秒）。
#:
#: 对端是"连接建立后**立刻**发请求"的，局域网内几乎瞬时到达，
#: 所以这个超时不必长。它只影响"根本不在 TCP 上发请求"的老客户端
#: （那种情况会白等这一下，然后退回 UDP 队列）。
_TCP_REQUEST_READ_TIMEOUT = 0.25

#: 关闭连接前排空接收缓冲的超时（秒）。见 :meth:`FileServer._drain`。
_DRAIN_TIMEOUT = 2.0

#: 目录流"等对端关连接"时允许的最长空闲（秒）。
#:
#: 目录流的长度不可信（附件里声明的是文件内容之和），只能读到 EOF。但对端
#: **未必会关连接**：实测原版把某些东西（``SendFace``）标成目录属性后发完
#: 自己声明的字节就不动了，我们干等到 30 秒超时、整条传输白费。
#: 收过数据之后再来一个空闲超时，就当流结束了 —— 后面还有"不是目录流就按
#: 普通文件收下"的兜底，不会丢数据。
_DIR_STREAM_IDLE_TIMEOUT = 5.0

#: 发送限速参数的取值范围上界。
#:
#: 原版的限速**不是字节速率，而是一个"延迟参数"** —— 飞秋 3.0.0.1 里那个
#: 编辑框的提示原文是（``feiq_intel/strings_utf16.txt`` 第 8821 行）::
#:
#:     发送文件网速限制(0-10000,0不限制,值越大速度越小)
#:
#: 按钮原文是 ``应用限速值``（同上 16243 行），所在窗是 ``文件传送监视``
#: （20556 行；菜单项 ``文件传送监视(&F)`` 38135 行）。
#: 所以复刻版也照这个语义做：**0 = 不限速，值越大越慢**，范围 0~10000。
LIMIT_RANGE = 10000

#: 限速参数取满（10000）时，每块之间的等待秒数。
#:
#: 原版"值→延迟"的精确换算表在反汇编里没挖出来，但**方向**是确定的
#: （值越大越慢）。这里取一个既够慢又没慢到没法用的上界：每 64 KB 等 0.25 秒
#: ≈ **256 KB/s** —— 相对局域网满速（~10 MB/s）是 1/40，足以让出带宽，
#: 又不会让 100 MB 的文件要传一整天。
#: 换算出的**等效速率**由 :func:`limit_to_bytes_per_second` 给界面显示（§2.49）。
MAX_LIMIT_DELAY = 0.25


def limit_to_delay(limit: int) -> float:
    """把 0~10000 的限速参数换算成"每块之间的等待秒数"。"""
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return 0.0
    if value <= 0:
        return 0.0
    value = min(value, LIMIT_RANGE)
    return MAX_LIMIT_DELAY * value / LIMIT_RANGE


def limit_to_bytes_per_second(limit: int) -> float:
    """把限速参数换算成**等效速率**（字节/秒）；``0`` 返回 ``0.0`` = 不限速。

    "值越大越慢"是个反直觉的旋钮（§2.49）：用户把值当 KB/s 填，填 1024 以为
    是 1 MB/s，实际得到 2.4 MB/s；填 2230 反而变成 1.1 MB/s。所以界面上必须
    把这个值翻译成人话，否则"限速"这件事永远说不清。

    换算依据就是 :func:`limit_to_delay` —— 每 ``TRANSFER_CHUNK_BYTES`` 等
    ``delay`` 秒（发数据本身的时间忽略不计）。
    """
    delay = limit_to_delay(limit)
    if delay <= 0:
        return 0.0
    return TRANSFER_CHUNK_BYTES / delay


def format_rate(bps: float) -> str:
    """把字节/秒格式化成 ``"1.1 MB/s"`` / ``"262 KB/s"``；``0`` = ``"不限速"``。"""
    if bps <= 0:
        return "不限速"
    if bps >= 1024 * 1024:
        return f"{bps / (1024 * 1024):.1f} MB/s"
    return f"{bps / 1024:.0f} KB/s"


class _Throttle:
    """限速闸门：把"限速参数"变成"每块之间的等待"。

    ★ 不能写成"每发一块就 ``sleep(delay)``"。那样**实际速率 = 块大小 /
    (delay + 传输耗时)** —— 块越大越快，机器越快越快，限出来的速度完全
    不受控。这里改成维护"下一块应该发出去的时刻"：传输本身花掉的时间可以
    抵扣等待，稳态下每块间隔就恰好是 ``delay``。

    ★ 也**不能对睡眠时长做补偿式累加**：如果某一块因为系统卡顿多花了 2 秒，
    补偿式写法会把后面几十块的等待全部取消（"欠债"越滚越多），限速形同虚设。
    所以下一时刻只用 ``max(next + delay, now)`` 往前推，欠的债直接丢掉。
    """

    def __init__(self, limit: int = 0, provider: Optional[Callable[[], int]] = None) -> None:
        #: 动态取值函数（§2.31）：给了就**每块**重新读一次限速值 ——
        #: 否则限速快照在连接建立那一刻，"应用限速值"对正在传输的文件
        #: 完全无效（用户实测：开始传输后再调限速没用了）。
        self._provider = provider
        self._delay = 0.0
        self._next = 0.0
        self.set_limit(limit)

    @property
    def delay(self) -> float:
        return self._delay

    @property
    def active(self) -> bool:
        return self._delay > 0

    def set_limit(self, limit: int) -> None:
        self._delay = limit_to_delay(limit)
        self._next = 0.0

    def wait(self) -> None:
        """在"读过一块 / 发过一块"之后调用。"""
        if self._provider is not None:
            # 每块重读：用户中途改限速（含改回 0 = 不限）下一块立即生效。
            # int 读是原子的，不值得为它上锁。
            # ★ 只更新 _delay，**不许**调 set_limit —— 那会把 _next 归零，
            # 每块都从"现在 + delay"重算，"传输耗时抵扣等待"的节奏就没了，
            # 退化成 docstring 里警告的那种不受控写法。
            self._delay = limit_to_delay(self._provider())
        delay = self._delay
        if delay <= 0:
            return
        now = time.monotonic()
        if self._next > now:
            time.sleep(self._next - now)
            self._next = max(self._next + delay, time.monotonic())
        else:
            self._next = now + delay



# --------------------------------------------------------------------------
# 发送侧：文件服务
# --------------------------------------------------------------------------


@dataclass
class _PendingSend:
    """一次待处理的发送请求。"""

    file_id: int
    local_path: str
    peer_ip: str
    #: 对端要求的**起始偏移**（断点续传）。0 = 从头发。
    offset: int = 0
    #: 目录流回复时要不要带那 3076 字节头部（**由对端的请求形状决定**，§2.58）。
    #:
    #: 一手抓包：原版接收端发的请求附加段只有 2 段 ``<报文号>:<文件号>``，
    #: 原版发送端回的是**裸条目**（243 字节，一个头部字节都没有）；而带第 3 段
    #: 偏移的请求，原版回的是"头部 + 条目"的整条流。
    #: 默认 ``True`` 是为了**保住已经验证通过的方向**（原版 → 我们，以及
    #: 我们 → 我们）：只有明确看到"2 段式请求"时才降级成裸条目。
    with_header: bool = True


def _parse_offset(text: str, size: int) -> int:
    """解析请求报文里的**起始偏移**字段（第三个值），并做可判定校验。

    与文件号同一个套路：**进制不赌，用"哪个读法说得通"来挑**。
    文件号是拿登记表查得到的那个进制；偏移没有表可查，但有一个更好的判据 ——
    **合法的续传起点必须落在 ``[0, size)`` 里**：

    * 参考实现（``compilelife/feiq``）三个值都用粘性 ``std::hex`` 输出，
      所以在飞秋那边它就是个十六进制数；
    * 万一某个客户端直接写了十进制（比如 ``1048576``），按十六进制读会得到
      16 MB，**对一个小文件就越界了**，于是退回十进制正好读对。

    ``size`` 是本地真实文件大小，与对端无关，所以这个判据是可靠的。
    两个进制都越界就当成"没有续传"，从 0 开始 —— 传一份完整的文件永远是对的，
    而按错误的偏移续传会把文件写坏。
    """
    raw = (text or "").replace("\x00", "").strip()
    if not raw or size <= 0:
        return 0
    for base in (16, 10):
        try:
            value = int(raw, base)
        except ValueError:
            continue
        if 0 <= value < size:
            return value
    return 0


#: 任务表只留最近这么多条；同时最多 8 个发送连接线程。
_MAX_TASK_HISTORY = 256
_MAX_SEND_CONNS = 8


def _trim_tasks(tasks: dict) -> None:
    while len(tasks) > _MAX_TASK_HISTORY:
        tasks.pop(next(iter(tasks)))


class FileServer:
    """TCP 文件发送服务。

    与 UDP 共用端口号（IPMSG 惯例：TCP 与 UDP 都监听同一端口号），
    因为 TCP/UDP 端口空间相互独立，不会冲突。
    """

    def __init__(self, port: int = 2425) -> None:
        self.port = port
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._accept_thread: Optional[threading.Thread] = None
        self._running = threading.Event()
        self._send_slots = threading.BoundedSemaphore(_MAX_SEND_CONNS)

        #: 发送限速参数（0 = 不限速，0~10000，值越大越慢）。见 :data:`LIMIT_RANGE`。
        self._limit = 0

        #: 每对端的待发队列：ip -> [请求]
        self._queues: dict[str, list[_PendingSend]] = {}
        #: 已登记的可发送文件： (ip, file_id) -> 本地路径
        self._registry: dict[tuple[str, int], str] = {}
        self._lock = threading.RLock()

        #: 回调
        self.on_progress: Optional[Callable[[TransferTask], None]] = None
        self.on_done: Optional[Callable[[TransferTask], None]] = None
        self.on_error: Optional[Callable[[TransferTask, str], None]] = None
        self.on_log: Optional[Callable[[str], None]] = None

        self._tasks: dict[str, TransferTask] = {}

    # ---------------- 生命周期 ----------------

    def start(self) -> None:
        if self._sock is not None:
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("", self.port))
            sock.listen(32)
        except OSError:
            # bind/listen 失败时套接字还没挂到 self._sock 上，
            # stop() 不会管它，必须在这里自己关掉。
            sock.close()
            raise
        self._sock = sock
        self._running.set()
        self._accept_thread = threading.Thread(
            target=self._accept_loop, name="linx-tcp-accept", daemon=True
        )
        self._accept_thread.start()
        self.log(f"文件服务已监听 TCP {self.port}")

    def stop(self) -> None:
        self._running.clear()
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    # ---------------- 登记与请求 ----------------

    @property
    def rate_limit(self) -> int:
        """当前发送限速参数（0 = 不限速）。"""
        return self._limit

    def set_rate_limit(self, limit: int) -> None:
        """设置发送限速参数（``0`` = 不限速，``1~10000`` 越大越慢）。

        对**正在传输**的文件立即生效：每个连接在自己的循环里读这个值，
        下一块就用新值。原版也是"应用限速值"按下去立刻见效。
        """
        try:
            value = int(limit)
        except (TypeError, ValueError):
            value = 0
        self._limit = max(0, min(LIMIT_RANGE, value))

    def register(self, peer_ip: str, attachment: Attachment, local_path: str) -> None:
        """登记"待对方来取"的文件。"""
        with self._lock:
            self._registry[(peer_ip, attachment.file_id)] = local_path

    def enqueue_request(self, peer_ip: str, file_id: int) -> bool:
        """收到 GETFILEDATA 时调用，把请求排入该对端队列。"""
        with self._lock:
            path = self._registry.get((peer_ip, file_id))
        if path is None:
            # ★ 原版请求文件夹时，回给我们的文件号未必是附件里那个
            #   （它自己那侧对目录固定用 0）。该对端只等一个目录时直接认下来，
            #   否则这条请求会被当成"未登记的文件号"丢掉，对端一直等到超时。
            fallback = self._sole_dir_id(peer_ip)
            if fallback is not None:
                self.log(
                    f"{peer_ip} 请求的文件号 {file_id:#x} 未登记，"
                    f"按唯一的目录 {fallback:#x} 处理"
                )
                file_id = fallback
            else:
                self.log(f"对方 {peer_ip} 请求未登记的文件号 {file_id:#x}")
                return False
        with self._lock:
            self._queues.setdefault(peer_ip, []).append(
                _PendingSend(file_id=file_id, local_path=path, peer_ip=peer_ip)
            )
            return True

    def _sole_dir_id(self, peer_ip: str) -> Optional[int]:
        """该对端登记里**唯一**的目录的文件号；没有或不止一个时返回 None。"""
        with self._lock:
            ids = [
                fid
                for (ip, fid), path in self._registry.items()
                if ip == peer_ip and os.path.isdir(path)
            ]
        return ids[0] if len(ids) == 1 else None

    def release(self, peer_ip: str, file_id: int) -> None:
        """对方宣告放弃接收。"""
        with self._lock:
            self._registry.pop((peer_ip, file_id), None)
            q = self._queues.get(peer_ip)
            if q:
                rest = [r for r in q if r.file_id != file_id]
                if rest:
                    self._queues[peer_ip] = rest
                else:
                    self._queues.pop(peer_ip, None)

    # ---------------- 接受连接并推送 ----------------

    def _accept_loop(self) -> None:
        sock = self._sock
        if sock is None:
            return
        while self._running.is_set():
            try:
                conn, addr = sock.accept()
            except OSError:
                break
            peer_ip = addr[0]
            if not self._send_slots.acquire(blocking=False):
                self.log(f"并发发送连接已满（{_MAX_SEND_CONNS}），暂拒 {peer_ip}")
                try:
                    conn.close()
                except OSError:
                    pass
                continue
            threading.Thread(
                target=self._serve_one_guarded,
                args=(conn, peer_ip),
                name=f"linx-tcp-send-{peer_ip}",
                daemon=True,
            ).start()

    def _serve_one_guarded(self, conn: socket.socket, peer_ip: str) -> None:
        try:
            self._serve_one(conn, peer_ip)
        finally:
            self._send_slots.release()

    def _serve_one(self, conn: socket.socket, peer_ip: str) -> None:
        """为一个已接受的连接选择文件并推送。"""
        is_dir = False
        sent = 0
        # 目录流发完后**不要立刻 FIN**（§2.54）。原版发文件夹时把整条流写完
        # 就停在原地不动，由接收端的空闲超时收场；我们 1.4.8 之前是写完马上
        # `shutdown(SHUT_WR)`。抓包看得很清楚：对端把 3332 字节全 ACK 了、
        # 连我们的 FIN 也 ACK 了，然后在 0.01 秒内报"共 0 个文件"。
        # 也就是说**字节送到了、格式也对**（和 report.part 逐条比过），
        # 它是被"我们主动关连接"这件事判死的 —— 见 §2.54。
        hold_open = False
        try:
            # 优先用**对端在 TCP 上发来的请求报文**定位文件：
            # 它与当前连接一一对应，比"按对端 FIFO 取队列"更准 ——
            # 多文件并发时，取队列有可能把 A 的数据发给要 B 的连接。
            pending = None
            if self._has_registry_for(peer_ip):
                pending = self._pending_from_tcp(conn, peer_ip)

            if pending is None:
                # 对端没在 TCP 上发请求（只发了 UDP 的 GETFILEDATA，
                # 例如老版飞鸽传书），退回按队列取。
                with self._lock:
                    q = self._queues.get(peer_ip) or []
                    pending = q.pop(0) if q else None
                    if not q:
                        self._queues.pop(peer_ip, None)

            if pending is None:
                # 仍然没有：可能是探测连接或过期重连，直接关闭
                self.log(f"来自 {peer_ip} 的连接没有对应的发送请求，已关闭")
                return

            # 目录：对端要的是一条"清单流"，长度得现算（头部 + 条目头 + 文件内容）。
            is_dir = os.path.isdir(pending.local_path)
            entries = dirpack.scan_dir(pending.local_path) if is_dir else []
            # ★ 回不带头部由**请求形状**决定（§2.58，见 `_PendingSend.with_header`）。
            #   `FEIQ_DIR_REPLY_SHAPE` 只是真机实验开关（bare / header），默认不设。
            with_header = pending.with_header
            forced = (os.environ.get("FEIQ_DIR_REPLY_SHAPE") or "").strip().lower()
            if forced in ("bare", "header"):
                with_header = forced == "header"
                self.log(f"目录流形状被 FEIQ_DIR_REPLY_SHAPE 强制为 {forced}（实验）")
            size = (
                dirpack.stream_size(entries, with_header=with_header)
                if is_dir
                else os.path.getsize(pending.local_path)
            )
            # ★ 断点续传：对端可能要求"从第 N 字节开始发"。
            #
            # 这一位以前是**被整个忽略**的（只读 fields[1] 当文件号），
            # 因为当时没有任何路径会让 offset > 0，所以一直没暴露。
            # 一旦接上"接收侧从 .part 续传"，忽略它就会把文件从第 0 字节
            # 重新发一遍、接在 .part 后面 —— 结果是**文件悄悄坏掉**。
            #
            # 目录流不续传：它是"一条自描述流"，从中间接上没有意义。
            start = (
                0
                if is_dir
                else (pending.offset if 0 < pending.offset < size else 0)
            )

            task = TransferTask(
                peer_ip=peer_ip,
                attachment=Attachment(
                    file_id=pending.file_id,
                    name=os.path.basename(pending.local_path),
                    size=size,
                    file_type=FileType.DIR if is_dir else FileType.REGULAR,
                ),
                direction=Direction.OUT,
                state=TransferState.ACTIVE,
                local_path=pending.local_path,
                started_at=time.time(),
                file_id=pending.file_id,
            )
            self._tasks[task.uid] = task
            _trim_tasks(self._tasks)

            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sent = start
            task.transferred = start
            if start:
                self.log(f"从第 {start} 字节续传 {task.attachment.name} → {peer_ip}")
            # 每个连接一个闸门：限速是"每条传输自己的速度"，而不是
            # "所有传输加起来的墙钟间隔" —— 后者在只发一个文件时会莫名其妙
            # 地慢一半（两个连接互相比着谁先睡醒）。
            # 传 provider 让**正在传输**的连接每块重读限速值（§2.31）：
            # `set_rate_limit` 的 docstring 一直声称"正在传输立即生效"，
            # 实际这里以前快照的是旧值 —— 注释与行为不符，用户实测抓到。
            throttle = _Throttle(self._limit, lambda: self._limit)
            if is_dir:
                # 实验钩子（§2.55）：对端发来 GETDIRFILES 之后，我们 0.2ms 就把
                # 整条流推回去；原版是边读盘边推，天然慢一些。MFC 异步 socket
                # 若"还没进入接收状态就收到数据"会把这段当噪声丢掉 —— 用一个
                # 可调延迟把它和"解析失败"分开。默认 0（不改变正常行为）。
                delay = float(os.environ.get("FEIQ_DIR_START_DELAY", "0") or 0)
                if delay > 0:
                    self.log(f"目录流延迟 {delay:.2f}s 再发（实验）→ {peer_ip}")
                    time.sleep(delay)
                # 一条连接把整棵目录树吐完 —— 原版发文件夹就是这么走的
                # （不是"逐文件协商"，见 §2.46 的样本证据）。
                # 诊断：把**头部 16 字节**和**首条条目**记下来，与对端发来的流对照，
                # 能立刻看出是"头部不对"还是"条目不对"（§2.47 排查用）。
                self.log(
                    f"目录清单流：{len(entries)} 条，预计 {dirpack.stream_size(entries, with_header=with_header)}"
                    f" 字节，回复形状 {'头部+条目' if with_header else '裸条目（无头部）'}"
                    + (f"，首条 {entries[0].encode()[:96]!r}" if entries else "")
                )
                # ★ 分片节奏必须照原版（§2.57）：**头部 3076 字节单独写一次，
                #   之后条目/文件内容各自成段**。
                #
                #   实测原版发送端（虚机原版 → 我们的接收端，zzq3，3326 字节）
                #   在 socket 上就是这么切的：
                #       #0 3076 字节（头部，0.9ms）
                #       #1   79 字节（+0.3ms）
                #       #2  115 字节（+0.1ms）
                #       #3   56 字节（+40.9ms）
                #   ⇒ 它**不是**一条大块写出去的。
                #
                #   1.4.8 曾把它们攒成 64KB 再发（当时的判断是"头部单独发会让
                #   对端读到头部+零条目"），结果反而和原版反着来 —— 加上那时
                #   条目顺序还是"子目录在前"，那个结论被顺序问题污染了。
                #   现在顺序已对齐原版，分片也照原版：逐块 sendall，不攒。
                for chunk in dirpack.iter_stream(entries, with_header=with_header):
                    conn.sendall(chunk)
                    sent += len(chunk)
                    task.transferred = sent
                    if self.on_progress:
                        self.on_progress(task)
                    if sent < size:
                        throttle.wait()
                self.log(
                    f"已发送目录 {task.attachment.name}"
                    f"（{sum(1 for e in entries if e.file_type == dirpack.TYPE_FILE)}"
                    f" 个文件，{sent} 字节）→ {peer_ip}"
                )
                # 目录流写完就停手，绝不主动 FIN（§2.54）。对端要么自己关
                # （那就是它收完了），要么被空闲超时收场 —— 两条都是它认的
                # 正常路径；我们插一脚送 FIN，它反而判"接收失败 共0个文件"。
                hold_open = True
            else:
                with open(pending.local_path, "rb") as fh:
                    if start:
                        fh.seek(start)
                    while True:
                        # ★ 1.10.11：只发邀约里声明的那 size 个字节。文件在读盘
                        #   期间可能变长（日志），多发会把对端按"长度不符"拒收。
                        limit = TRANSFER_CHUNK_BYTES
                        if size:
                            limit = min(limit, max(0, size - sent))
                            if limit == 0:
                                break
                        chunk = fh.read(limit)
                        if not chunk:
                            break
                        conn.sendall(chunk)
                        sent += len(chunk)
                        task.transferred = sent
                        if self.on_progress:
                            self.on_progress(task)
                        if sent < size:
                            # 最后一块后面不用等 —— 否则每个文件都白拖一个 delay，
                            # 发 200 张图就白白多花 50 秒。
                            throttle.wait()

            task.state = TransferState.DONE
            task.finished_at = time.time()
            task.transferred = sent
            if not is_dir:
                self.log(f"已发送 {task.attachment.name}（{sent} 字节）→ {peer_ip}")
            with self._lock:
                self._registry.pop((peer_ip, pending.file_id), None)
            if self.on_done:
                self.on_done(task)

        except Exception as exc:
            log.exception("发送文件失败")
            hint = ""
            if isinstance(exc, (ConnectionResetError, ConnectionAbortedError)):
                hint = "（对端主动断开）"
                if is_dir:
                    # 目录只在"推清单流"时才会被对端断掉：要么它不接受这条流
                    # 的形状，要么它自己落不了盘（最常见：它的接收目录里
                    # **已经有同名的文件/目录**，建不了目标文件夹就整条放弃）。
                    hint += (
                        "：对端已经认出了这是文件夹并发来 GETDIRFILES，但开始接收后立刻"
                        "中断。请先检查对端接收目录里是否已存在同名文件"
                        f"（我们只发出了 {sent} 字节）"
                    )
            self.log(f"发送文件失败{hint}: {exc}")
        finally:
            # 优雅关闭：先只关"写"，告诉对端数据发完了；再把对端可能发来的
            # 请求报文读干净。**带着未读数据直接 close，Windows 会发 RST**，
            # 对端就会报 WinError 10053/10054（"连接被中止"）—— 而数据其实
            # 已经收全了，纯粹是被 RST 弄脏的。
            #
            # ⚠ 目录流例外（§2.54）：不送 FIN，只等对端自己关。
            if hold_open:
                waited = self._wait_peer_close(conn)
                self.log(
                    f"目录流写完，保持连接 {waited:.2f}s 后由对端先行关闭 → {peer_ip}"
                    if waited < _DIR_STREAM_IDLE_TIMEOUT
                    else f"目录流写完，对端 {waited:.2f}s 内没有关连接（空闲超时收场）"
                    f" → {peer_ip}"
                )
            else:
                try:
                    conn.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                self._drain(conn)
            try:
                conn.close()
            except OSError:
                pass

    def _wait_peer_close(self, conn: socket.socket) -> float:
        """不送 FIN，只等对端关连接（或空闲超时）。返回等了多少秒。

        用于目录流（§2.54）。对端收完清单后会自己 ``close``，此时 ``recv``
        返回 ``b""``；它若一直不关，就白等 ``_DIR_STREAM_IDLE_TIMEOUT`` 秒，
        和"原版发完不动"的行为一致。
        """
        started = time.time()
        try:
            conn.settimeout(_DIR_STREAM_IDLE_TIMEOUT)
            while True:
                if not conn.recv(4096):
                    break
        except (TimeoutError, OSError):
            pass
        return time.time() - started

    def _drain(self, conn: socket.socket) -> None:
        """把连接上残留的数据读干净，避免"未读数据 + close"触发 RST。"""
        try:
            conn.settimeout(_DRAIN_TIMEOUT)
            while conn.recv(4096):
                pass
        except (TimeoutError, OSError):
            pass

    def _has_registry_for(self, peer_ip: str) -> bool:
        """该对端是否登记过"待对方来取"的文件。

        用来决定裸连接要不要花时间去读 TCP 请求报文：没登记过任何文件的
        对端连上来，多半是探测或过期重连，直接关掉即可，不必等一个读超时。
        """
        with self._lock:
            return any(ip == peer_ip for ip, _ in self._registry)

    def _pending_from_tcp(
        self, conn: socket.socket, peer_ip: str
    ) -> Optional["_PendingSend"]:
        """从 TCP 连接上读一条 IPMSG 请求报文，据此定位要发送的文件。

        **这一步是协议的实际做法，不是可有可无的兼容。**

        证据来自一个与飞秋**实测互通**的独立实现（``compilelife/feiq``，
        ``feiqlib/feiqcommu.cpp``）：

        * 发送方 ``onTcpClientConnected()``：``accept`` 之后**第一件事就是
          ``recv()``**，把收到的报文解析成 ``报文号/文件号/偏移``，
          再回调去推对应的文件；
        * 接收方 ``requestFileData()``：TCP ``connect`` 成功后**立刻
          ``send()`` 一个完整 IPMSG 报文**，然后才开始 ``recv`` 数据。

        所以"接收方只在 UDP 上发 ``GETFILEDATA``、TCP 上什么都不发"是行不通的：
        发送方会一直阻塞在 ``recv`` 上，两边互等到超时 —— 现象正是
        **"文件邀约收得到（UDP 阶段正常），文件却永远传不完（TCP 阶段死等）"**。

        这里只在 UDP 队列为空时才读，好处是两种客户端都能兼容：
        只发 UDP 请求的一方不会为此多等一个超时。
        """
        original = conn.gettimeout()
        conn.settimeout(_TCP_REQUEST_READ_TIMEOUT)
        try:
            data = conn.recv(4096)
        except (TimeoutError, OSError):
            return None
        finally:
            try:
                conn.settimeout(original)
            except OSError:
                pass

        if not data:
            return None

        packet = pkt.Packet.from_bytes(data)
        if packet is None:
            self.log(f"来自 {peer_ip} 的 TCP 请求报文无法解析（{len(data)} 字节）")
            return None

        # 参考实现的附加段是 `<报文号>:<文件号>:<偏移>:`，三个值都是十六进制
        fields = (packet.extra or "").replace("\x00", "").strip().rstrip(":").split(":")
        if len(fields) < 2:
            return None

        # ★ 请求形状决定回应形状（§2.58）。两条一手样本：
        #
        #   原版接收端（虚机）发的：`…:98:6adbea4a:0:` ⇒ 附加段**2 段**
        #     （报文号:文件号），原版发送端回的是**裸条目**，243 字节，
        #     第一段直接就是 `0027:zzq6:000000000:2:14=…` —— 没有那 3076 字节头部；
        #   我们自己的接收端发的：`…:<报文号>:<文件号>:<偏移>` ⇒ **3 段**，
        #     原版回的整条流首片正好 3076 字节（原版 → 我们 已通，zzq3 = 3326）。
        #
        # 所以"带偏移段"就是"整条流（含头部）"的语义标记。我们以前无脑回
        # 带头部的整条流，对 2 段式请求就是多塞了 3076 字节头部 ——
        # 对端按第一个条目位置解析，直接判"共 0 个文件"。
        with_header = len(fields) >= 3 and bool(fields[2].strip())

        # 进制不赌：十六进制读法与十进制读法哪个能在登记表里查到，就用哪个
        file_id = -1
        for base in (16, 10):
            try:
                candidate = int(fields[1], base)
            except ValueError:
                continue
            with self._lock:
                path = self._registry.get((peer_ip, candidate))
            if path is not None:
                file_id = candidate
                break

        if file_id < 0:
            # 同 ``enqueue_request``：原版请求文件夹时可能不回声我们给的号。
            fallback = self._sole_dir_id(peer_ip)
            if fallback is None:
                self.log(f"来自 {peer_ip} 的 TCP 请求未匹配到已登记文件，已忽略")
                return None
            file_id = fallback
            with self._lock:
                path = self._registry.get((peer_ip, file_id))
            if path is None:  # 极端竞态：刚被 release 掉
                self.log(f"来自 {peer_ip} 的 TCP 请求未匹配到已登记文件，已忽略")
                return None
            self.log(
                f"TCP 请求的文件号未登记，按唯一的目录 {file_id:#x} 处理（{peer_ip}）"
            )

        # 诊断：把**请求命令**也记下来。对端把附件当"文件"还是"文件夹"，
        # 直接体现在它发的是 GETFILEDATA(0x60) 还是 GETDIRFILES(0x62) ——
        # 这比看界面可靠（§2.46 排查"文件夹过去变成文件"就靠这一行）。
        self.log(
            f"从 TCP 请求报文识别出文件号 {file_id:#x}"
            f"（对端 {peer_ip}，请求命令 {command_name(packet.command_id)}，"
            f"附加段 {len(fields)} 段 ⇒ 目录流"
            f"{'带' if with_header else '不带'}头部）"
        )
        if os.path.isdir(path):
            # 目录流不支持续传，偏移按 0 处理（也不算 getsize —— 目录的大小没意义）
            size = 0
        else:
            try:
                size = os.path.getsize(path)
            except OSError:
                size = 0
        offset = _parse_offset(fields[2] if len(fields) > 2 else "", size)
        if offset:
            self.log(f"对端要求从第 {offset} 字节续传 {os.path.basename(path)}")
        return _PendingSend(
            file_id=file_id,
            local_path=path,
            peer_ip=peer_ip,
            offset=offset,
            with_header=with_header,
        )

    def log(self, text: str) -> None:
        log.info(text)
        if self.on_log:
            self.on_log(text)


# --------------------------------------------------------------------------
# 接收侧：下载器
# --------------------------------------------------------------------------


class FileReceiver:
    """主动到发送方拉取文件数据。"""

    def __init__(self) -> None:
        self.on_progress: Optional[Callable[[TransferTask], None]] = None
        self.on_done: Optional[Callable[[TransferTask], None]] = None
        self.on_error: Optional[Callable[[TransferTask, str], None]] = None
        self.on_log: Optional[Callable[[str], None]] = None

        self._cancel: set[str] = set()
        self._lock = threading.Lock()
        self.tasks: dict[str, TransferTask] = {}

        #: 传输**失败**时保留 ``.part``（断点）的最小文件字节数。
        #:
        #: ``0`` = 失败一律不留断点（库的默认值，测试与"只想传完就算"的调用方
        #: 用这个）。引擎会按设置里的"断点续传阈值"把它设成 1 MB ——
        #: 官网原文:「默认文件大于 1M 时才开启」。
        self.resume_min_bytes: int = 0

    def cancel(self, task_uid: str) -> None:
        with self._lock:
            self._cancel.add(task_uid)

    def download(
        self,
        peer_ip: str,
        attachment: Attachment,
        save_path: str,
        *,
        peer_port: int = 2425,
        offset: int = 0,
        timeout: float = 30.0,
        request_wire: bytes = b"",
        is_dir: bool = False,
    ) -> TransferTask:
        """同步下载一个文件（应在后台线程中调用）。

        :param offset: 断点续传起点字节数，对应飞秋的"断点续传"
        :param request_wire: **TCP 连接建立后要立刻发出去的请求报文**。
            对端的发送侧 ``accept`` 之后第一件事就是 ``recv`` 它，收不到会
            一直阻塞（见 :meth:`FileServer._pending_from_tcp`）。由上层用
            ``LinxService.build_tcp_file_request`` 构造。留空则退化为旧行为
            （只靠 UDP 的 ``GETFILEDATA``），仅用于测试。
        :param is_dir: 这是**文件夹**。对端发来的是一条"清单流"：既没有可靠
            的长度（附件里声明的是"文件内容之和"，比实际字节流少掉全部头部），
            也不能截断在某个偏移上 —— 所以必须读到 EOF，再按
            :mod:`linx.protocol.dirpack` 解包成目录树。
        """
        if is_dir:
            offset = 0
        task = TransferTask(
            peer_ip=peer_ip,
            attachment=attachment,
            direction=Direction.IN,
            state=TransferState.ACTIVE,
            local_path=save_path,
            file_id=attachment.file_id,
            started_at=time.time(),
        )
        self.tasks[task.uid] = task
        _trim_tasks(self.tasks)

        os.makedirs(os.path.dirname(os.path.abspath(save_path)) or ".", exist_ok=True)
        # 先落到临时文件，成功后再改名，避免半个文件被当成完整文件
        tmp_path = f"{save_path}.part"

        try:
            conn = socket.create_connection((peer_ip, peer_port), timeout=timeout)
        except OSError as exc:
            task.state = TransferState.FAILED
            task.error = f"无法连接发送方 {peer_ip}:{peer_port} —— {exc}"
            if self.on_error:
                self.on_error(task, task.error)
            return task

        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if request_wire:
                # ★ 必须先发这条请求报文再收数据。
                # 发送方的 accept 处理里第一件事就是 recv 它，收不到就一直
                # 阻塞在那里 —— 表现就是"连接建立了，但一个字节都传不过来"。
                conn.sendall(request_wire)
            mode = "ab" if offset else "wb"
            received = offset
            task.transferred = received
            if is_dir:
                # 见 _DIR_STREAM_IDLE_TIMEOUT：目录流只能等对端关连接，
                # 但"对端不关"必须能自己收场，否则整条传输挂到 30s 超时。
                conn.settimeout(_DIR_STREAM_IDLE_TIMEOUT)
            with open(tmp_path, mode) as fh:
                first_chunk = b""
                # 目录流分片采样（§2.57）：用来反推**原版发送端的写盘节奏** ——
                # 它到底是"头部单独写一次 + 逐条写"，还是"整条流一次写出"。
                # 我们自己的发送端要照它的节奏来，所以把这个量记下来比对。
                frag_no = 0
                last_at = time.monotonic()
                while True:
                    with self._lock:
                        if task.uid in self._cancel:
                            task.state = TransferState.CANCELLED
                            raise InterruptedError("用户取消")
                    try:
                        chunk = conn.recv(TRANSFER_CHUNK_BYTES)
                    except TimeoutError:
                        if is_dir and received > 0:
                            self.log(
                                f"{attachment.name} 的目录流等待超时"
                                f"（已收 {received} 字节），按流结束处理"
                            )
                            break
                        if is_dir:
                            # 一个字节都没来 ⇒ 不是"传一半断了"，而是**对端根本
                            # 没响应这条目录请求**（请求里的文件号/附加段形状对
                            # 不上时就是这样）。给它一句能直接照着查的话，别让
                            # 用户看到光秃秃的 timed out。
                            raise IOError(
                                f"对端没有回应目录请求（已连上 {peer_ip}:{peer_port}，"
                                f"文件号 {attachment.file_id:#x}）—— "
                                f"多半是 GETDIRFILES 的文件号/附加段与对端期望的不一致"
                            ) from None
                        raise
                    if not chunk:
                        break
                    if is_dir:
                        now = time.monotonic()
                        self.log(
                            f"{attachment.name} 目录流分片 #{frag_no}: "
                            f"{len(chunk)} 字节（距上一片 {(now - last_at) * 1000:.1f} ms）"
                        )
                        frag_no += 1
                        last_at = now
                    if not first_chunk:
                        first_chunk = chunk[:16]
                    fh.write(chunk)
                    received += len(chunk)
                    task.transferred = received
                    if self.on_progress:
                        self.on_progress(task)
                    # 目录流没有可靠的期望长度 ⇒ 只能读到对端关连接
                    if not is_dir and attachment.size and received >= attachment.size:
                        break

            # 长度校验。目录跳过：附件里那个 size 只算文件内容，不含头部。
            #
            # ★ 1.10.11（用户 2026-12-11：deepin 虚机发 linx.log 到本机收不下来）：
            #   实测报错「期望 10544 字节，实际 11284 字节」——多收了 740 字节。
            #   原因是发送方在读一个**正在增长的文件**（日志），邀约里写的是点击
            #   那一刻的大小，等真正读盘时它又长了。旧逻辑"多一个字节就判失败"，
            #   于是收下来的 .part 被丢掉，用户看到"收不下来"。
            #   多收按邀约长度截断即可；只有**少收**才是真的断了。
            if not is_dir and attachment.size:
                if received < attachment.size:
                    raise IOError(
                        f"接收长度不符：期望 {attachment.size} 字节，实际 {received} 字节"
                    )
                if received > attachment.size:
                    try:
                        os.truncate(tmp_path, attachment.size)
                    except OSError:
                        log.exception("按邀约长度截断失败（多余字节仍在文件尾部）")
                    self.log(
                        f"{attachment.name}：对端多发了 {received - attachment.size} 字节"
                        f"（文件在传输过程中变长，多半是日志），已按邀约长度截断"
                    )
                    received = attachment.size
                    task.transferred = received
            if is_dir and received == 0:
                raise IOError("对端没有发来任何目录数据")
            if is_dir:
                # 诊断：把对端目录流的**头 16 字节**留一行，跟原版样本
                # （`303c0000` + 3072 个 0）对照，就能判断头部是不是恒定魔数。
                self.log(
                    f"{attachment.name} 的目录流：{received} 字节"
                    f"（附件声明 {attachment.size}），头部 {first_chunk.hex()}"
                )

            as_directory = False
            if is_dir or dirpack.looks_like_dir_stream(tmp_path):
                # 走到这里说明落盘的是"目录清单流"：解包成真的目录树。
                # （后半句兜底：对端若把文件夹标成普通文件，光看附件看不出来，
                #  但内容头是 3076 字节的特征区，嗅一下就能认出来。）
                if not is_dir:
                    self.log(
                        f"{attachment.name} 其实是文件夹（对端没标目录类型），按目录解包"
                    )
                try:
                    result = dirpack.unpack_dir_stream(
                        tmp_path,
                        save_path,
                        on_progress=lambda done, total: self._on_unpack_progress(
                            task, done, total
                        ),
                    )
                except ValueError as exc:
                    # ★ 标成目录、内容却不是清单流。实测原版会把某些东西
                    #   （``SendFace``，5.9 MB）标成目录属性 —— 这种时候
                    #   **不能**报错丢数据，当普通文件收下即可。
                    self.log(
                        f"{attachment.name} 标成目录，但内容不是目录清单流"
                        f"（{exc}），按普通文件保存"
                    )
                else:
                    as_directory = True
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
                    task.state = TransferState.DONE
                    task.finished_at = time.time()
                    self.log(
                        f"已接收目录 {attachment.name}：{result.files} 个文件 / "
                        f"{result.dirs} 个子目录（清单流 {result.bytes} 字节，"
                        f"附件声明 {attachment.size} 字节）"
                    )
                    if self.on_done:
                        self.on_done(task)

            if not as_directory:
                os.replace(tmp_path, save_path)
                task.state = TransferState.DONE
                task.finished_at = time.time()
                self.log(f"已接收 {attachment.name}（{received} 字节）")
                if self.on_done:
                    self.on_done(task)

        except InterruptedError:
            self._cleanup_partial(tmp_path, task, allow_resume=not is_dir)
        except Exception as exc:
            log.exception("接收文件失败")
            task.state = TransferState.FAILED
            task.error = str(exc)
            self._cleanup_partial(tmp_path, task, allow_resume=not is_dir)
            if self.on_error:
                self.on_error(task, task.error)
        finally:
            try:
                conn.close()
            except OSError:
                pass

        return task

    def _on_unpack_progress(self, task: TransferTask, done: int, total: int) -> None:
        """解包阶段也报一次进度（大目录解包要几秒，界面不该一直卡在 100%）。"""
        task.transferred = max(task.transferred, total)
        if self.on_progress:
            self.on_progress(task)

    def _cleanup_partial(
        self, tmp_path: str, task: TransferTask, *, allow_resume: bool = True
    ) -> None:
        """收尾处理半截文件：该留的留（断点），该删的删。

        留不留分三种情况：

        ==================  ================================================
        结束方式              ``.part``
        ==================  ================================================
        用户取消（CANCELLED）  留 —— 这是老的"取消后可续传"行为
        失败（FAILED）        留，**仅当文件大于阈值且有已收数据**
        成功（DONE）          已 ``os.replace`` 改名，这里不会走到
        ==================  ================================================

        ★ 失败也留 `.part` 是这次补的（§2.23）：官网那句卖点是"省去了传大文件时
        因为**网络问题中断**又得重新开始传的烦恼"，而网络中断走的恰恰是
        ``FAILED`` 而不是用户取消 —— 原先只在取消时保留，等于续传对最需要它的
        场景完全不生效。

        阈值由 :attr:`resume_min_bytes` 决定（引擎按设置注入，默认 1 MB）：
        小文件重传一次比维护断点划算得多。

        :param allow_resume: 文件夹传一半的"断点"没有意义（对端给的是整条
            清单流，从中间接上没有语义），所以目录一失败就把 ``.part`` 删掉，
            免得用户下载目录里堆着一个几百 MB 的 ``xxx.part``。
        """
        keep = task.state == TransferState.CANCELLED
        if keep and not allow_resume:
            keep = False
        if not keep and task.state == TransferState.FAILED and allow_resume:
            floor = self.resume_min_bytes
            keep = (
                floor > 0
                and task.transferred > 0
                and (not task.total or task.total > floor)
            )
        if keep and os.path.exists(tmp_path):
            self.log(
                f"{task.attachment.name} 未传完（{task.transferred} 字节），"
                f"保留断点文件以便续传：{tmp_path}"
            )
            return
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass

    def log(self, text: str) -> None:
        log.info(text)
        if self.on_log:
            self.on_log(text)


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------


def safe_local_name(name: str) -> str:
    """把协议里的文件名转成安全的本地文件名（跨平台）。

    处理三类风险：
      1. 路径穿越（``..`` / 绝对路径）—— 目录传输时必须防
      2. Windows 非法字符 ``\\ / : * ? " < > |``
      3. Windows 保留设备名（CON/PRN/AUX/NUL/COM1-9/LPT1-9）
    """
    # 只取最后一段，丢弃任何目录成分
    name = name.replace("\\", "/").split("/")[-1].strip()
    name = name or "unnamed"

    for ch in '<>:"/\\|?*':
        name = name.replace(ch, "_")

    # 控制字符
    name = "".join(c for c in name if ord(c) >= 32)

    stem = name.split(".")[0].upper()
    reserved = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {
        f"LPT{i}" for i in range(1, 10)
    }
    if stem in reserved:
        name = f"_{name}"

    # 文件系统对单个名字的长度限制
    if len(name) > 200:
        root, ext = os.path.splitext(name)
        name = root[: 200 - len(ext)] + ext

    return name


def unique_path(directory: str, name: str) -> str:
    """若同名文件已存在，自动追加 (1)/(2)… 避免覆盖用户已有文件。"""
    candidate = os.path.join(directory, name)
    if not os.path.exists(candidate):
        return candidate
    root, ext = os.path.splitext(name)
    i = 1
    while True:
        candidate = os.path.join(directory, f"{root} ({i}){ext}")
        if not os.path.exists(candidate):
            return candidate
        i += 1


def safe_relative_path(name: str) -> str:
    """把协议里的名字转成安全的**相对路径**（保留子目录层级）。

    与 :func:`safe_local_name` 的区别很关键：目录传输时附件名形如
    ``资料包/子目录/b.txt``，如果按单文件名处理会把层级压平，
    所有文件都被倒进接收目录根下——重名互相覆盖、结构全丢。

    处理规则：
      * ``\\`` 统一成 ``/``（对端可能是 Windows）
      * 丢弃空段与 ``.``、``..``（防路径穿越）
      * 每一段单独走 :func:`safe_local_name`（Windows 非法字符、保留设备名）

    返回的路径始终用 ``/`` 分隔，由调用方决定是否 ``os.path.join``。
    """
    parts: list[str] = []
    for segment in (name or "").replace("\\", "/").split("/"):
        segment = segment.strip()
        if segment in ("", ".", ".."):
            continue
        parts.append(safe_local_name(segment))
    return "/".join(parts)


def unique_relative_path(root: str, rel_name: str) -> str:
    """在 ``root`` 下为相对路径 ``rel_name`` 找一个不冲突的落盘位置。

    目录本身此刻不必存在——真正创建目录是下载器在写文件前做的，
    这样"协商成功但用户没点接收"的邀约不会在磁盘上留下空目录。
    """
    parts = safe_relative_path(rel_name).split("/")
    if not parts or not parts[0]:
        parts = ["unnamed"]
    *dirs, filename = parts
    folder = os.path.join(root, *dirs) if dirs else root
    return unique_path(folder, filename)
