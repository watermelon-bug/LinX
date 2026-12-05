"""测试用的端口取号（两个测试模块共用一份，避免各写一遍再各自漂移）。

**为什么要专门写这个**：引擎在**同一个端口号**上既绑 UDP（``net/transport.py``）
又绑 TCP（``net/transfer.py``），而 Windows 的 TCP / UDP 排除区间
（``netsh int ipv4 show excludedportrange``）**不是同一套**，且是**动态**的
（Hyper-V / WinNAT 会随用随占）。于是"UDP 能绑"推不出"引擎起得来"。

更糟的是取号方式：``bind(("", 0))`` 在 Windows 上是**递增发放**的，
所以"取号失败就重试 32 次"其实是**连着的 32 个号**。一旦第 1 个号落进一条
宽 100 的排除区间，后面 31 次全在里面 —— **重试次数再大也没用**。

实测代价：2026-10-13 整轮测试因此挂了 24 条（全部倒在 ``setUp`` 里），
2026-10-17 又挂了 2 条。

正确做法是**从区间之外直接挑号**：先问一次 ``netsh`` 拿到排除区间，在动态
端口区间里把区间之外的号洗牌成一个池子，逐个验（UDP + TCP 都真绑一次）。
池子挑不出（或非 Windows）时退回原来的"``bind(0)`` + 复核"，功能不残废。
"""

from __future__ import annotations

import functools
import os
import random
import re
import socket
import subprocess

#: IANA 动态端口区间
EPHEMERAL_LOW, EPHEMERAL_HIGH = 49152, 65535

#: 本进程内已经发出去过的号（同一夹具要拿两个号时必须不同）
_ISSUED_PORTS: set[int] = set()

#: 池子游标 / 上一轮挑到哪儿了
_cursor = 0

#: 固定种子：让"这次挑到哪些号"可复现（顺序固定，但会被 ``_ISSUED_PORTS``
#: 与真实占用情况过滤，所以不同用例拿到的号仍然彼此不同）
_SEED = 0xC0FFEE


@functools.lru_cache(maxsize=4)
def _excluded_ranges(protocol: str) -> tuple[tuple[int, int], ...]:
    """``netsh`` 报出来的排除区间（非 Windows / 拿不到就返回空）。

    ⚠️ ``netsh`` **列不全**（动态占用不一定出现在里面），所以它只是"少踩几个
    坑"的辅助，最终判据仍然是**真绑一次**（见 :func:`port_is_bindable`）。
    """
    if not os.name == "nt":
        return ()
    try:
        done = subprocess.run(
            ["netsh", "int", "ipv4", "show", "excludedportrange", f"protocol={protocol}"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return ()
    ranges: list[tuple[int, int]] = []
    for line in (done.stdout or "").splitlines():
        numbers = re.findall(r"\d+", line)
        if len(numbers) < 2:
            continue
        start, end = int(numbers[0]), int(numbers[1])
        if 0 < start <= end < 65536:
            ranges.append((start, end))
    ranges.sort()
    return tuple(ranges)


def _blocked(port: int, ranges: tuple[tuple[int, int], ...]) -> bool:
    return any(start <= port <= end for start, end in ranges)


@functools.lru_cache(maxsize=1)
def _candidate_pool() -> tuple[int, ...]:
    """动态端口区间里、**两个协议都不排除**的号，洗牌一遍。"""
    tcp = _excluded_ranges("tcp")
    udp = _excluded_ranges("udp")
    pool = [
        port
        for port in range(EPHEMERAL_LOW, EPHEMERAL_HIGH + 1)
        if not _blocked(port, tcp) and not _blocked(port, udp)
    ]
    random.Random(_SEED).shuffle(pool)
    return tuple(pool)


def port_is_bindable(port: int) -> bool:
    """``port`` 上 **UDP 与 TCP 都**能绑定吗。

    TCP 侧不设 ``SO_REUSEADDR`` —— 与 ``net/transfer.py`` 的真实绑定方式一致，
    否则验出来的结果会比引擎乐观。
    """
    for kind in (socket.SOCK_DGRAM, socket.SOCK_STREAM):
        sock = socket.socket(socket.AF_INET, kind)
        try:
            sock.bind(("", port))
        except OSError:
            return False
        finally:
            sock.close()
    return True


def _claim(port: int) -> bool:
    if port in _ISSUED_PORTS or port == 0:
        return False
    if not port_is_bindable(port):
        return False
    _ISSUED_PORTS.add(port)
    return True


def free_udp_port(attempts: int = 64) -> int:
    """要一个**确认 UDP 与 TCP 都可绑定、且本进程内尚未发放过**的端口号。"""
    global _cursor

    pool = _candidate_pool()
    tried = 0
    while tried < attempts and _cursor < len(pool):
        port = pool[_cursor]
        _cursor += 1
        tried += 1
        if _claim(port):
            return port

    # 池子用完了（或池子为空）：退回"让内核发号 + 复核"的老路子。
    # 这条路上连续取号是递增的，落进排除区间时会连续失败 —— 所以只在
    # 池子失效时兜底，不作为主要手段。
    for _ in range(attempts):
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.bind(("", 0))
            port = probe.getsockname()[1]
        finally:
            probe.close()
        if _claim(port):
            return port

    raise RuntimeError("拿不到空闲的 UDP/TCP 端口（系统临时端口疑似耗尽）")


def reset() -> None:
    """清空"已发放"记录（给需要从零开始的测试用）。"""
    global _cursor
    _ISSUED_PORTS.clear()
    _cursor = 0
