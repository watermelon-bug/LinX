# -*- coding: utf-8 -*-
"""网段好友（"其他网段好友"）的地址解析、展开与分批探测。

对应飞秋设置页「网段好友IP设置」：

* 「从 … 到 …」追加的 **IP 范围**（``192.168.2.1-192.168.2.254`` 或单个 IP）
* 「刷新时，分批次增加其它网段好友」—— 每批 N 个地址、批间隔 T 秒
* 「刷新时从下面指定的IP列表中获取好友」—— 独立的固定 IP 列表（可写 ``ip:port``）

这里只放纯逻辑 + 一个扫描线程，不依赖 Qt；探测动作由调用方注入
（引擎里就是"单播一条 BR_ENTRY"）。
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

_IPV4_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")

#: 单次刷新最多展开多少个地址 —— 手滑填了个 /8 不能把整机拖死。
MAX_ADDRESSES = 65536
MAX_BATCH_SIZE = 65535
MIN_BATCH_INTERVAL = 0.1
DEFAULT_BATCH_SIZE = 255
DEFAULT_BATCH_INTERVAL = 3.0


def parse_ipv4(text: str) -> Optional[int]:
    """点分十进制 → 32 位整数；不合法返回 ``None``。"""
    m = _IPV4_RE.match((text or "").strip())
    if not m:
        return None
    parts = [int(x) for x in m.groups()]
    if any(p > 255 for p in parts):
        return None
    return (parts[0] << 24) | (parts[1] << 16) | (parts[2] << 8) | parts[3]


def format_ipv4(value: int) -> str:
    return ".".join(str((value >> shift) & 0xFF) for shift in (24, 16, 8, 0))


def parse_range(text: str) -> Optional[tuple[int, int]]:
    """把一行解析成 ``(起, 止)``。支持 ``a.b.c.d`` 与 ``a.b.c.d-e.f.g.h``。"""
    if not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw:
        return None
    if "-" in raw:
        left, _, right = raw.partition("-")
        start, end = parse_ipv4(left), parse_ipv4(right)
        if start is None or end is None or start > end:
            return None
        return start, end
    single = parse_ipv4(raw)
    return (single, single) if single is not None else None


def format_range(start: int, end: int) -> str:
    if start == end:
        return format_ipv4(start)
    return f"{format_ipv4(start)}-{format_ipv4(end)}"


def parse_target(text: str) -> Optional[tuple[str, Optional[int]]]:
    """解析 ``ip`` 或 ``ip:port``（IP 列表条目；端口省略 = 本端监听端口）。"""
    raw = (text or "").strip()
    if not raw:
        return None
    if ":" in raw:
        host, _, port_text = raw.rpartition(":")
        if parse_ipv4(host) is None:
            return None
        try:
            port = int(port_text)
        except ValueError:
            return None
        if not 1 <= port <= 65535:
            return None
        return host, port
    if parse_ipv4(raw) is None:
        return None
    return raw, None


@dataclass
class SubnetScanConfig:
    """一次刷新要探测哪些地址、怎么分批。"""

    ranges: list[str] = field(default_factory=list)
    ip_list: list[str] = field(default_factory=list)
    use_ip_list: bool = False
    batch_enabled: bool = False
    batch_size: int = DEFAULT_BATCH_SIZE
    batch_interval: float = DEFAULT_BATCH_INTERVAL
    limit: int = MAX_ADDRESSES


def expand_ranges(
    entries: Iterable[str], *, limit: int = MAX_ADDRESSES
) -> tuple[list[tuple[str, Optional[int]]], bool]:
    """把若干 IP 段展开成 ``[(host, None), ...]``；去重、保序、封顶。

    返回 ``(targets, truncated)``，``truncated=True`` 表示因超上限被截断
    （或遇到非法条目之外还有剩余没展开）。
    """
    out: list[tuple[str, Optional[int]]] = []
    seen: set[str] = set()
    examined = 0
    for entry in entries or []:
        parsed = parse_range(entry)
        if parsed is None:
            continue
        start, end = parsed
        for value in range(start, end + 1):
            if examined >= limit:
                return out, True
            examined += 1
            ip = format_ipv4(value)
            if ip in seen:
                continue
            seen.add(ip)
            out.append((ip, None))
    return out, False


def expand_ip_list(
    entries: Iterable[str], *, limit: int = MAX_ADDRESSES
) -> list[tuple[str, Optional[int]]]:
    """展开指定 IP 列表（``ip`` / ``ip:port``），去重保序，非法条目跳过。"""
    out: list[tuple[str, Optional[int]]] = []
    seen: set[tuple[str, Optional[int]]] = set()
    for entry in entries or []:
        parsed = parse_target(entry)
        if parsed is None or parsed in seen:
            continue
        seen.add(parsed)
        out.append(parsed)
        if len(out) >= limit:
            break
    return out


def build_targets(cfg: SubnetScanConfig) -> tuple[list[tuple[str, Optional[int]]], bool]:
    """按配置汇总本轮要探测的全部地址（范围在前，IP 列表在后，整体去重）。"""
    limit = max(1, int(cfg.limit or MAX_ADDRESSES))
    targets, truncated = expand_ranges(cfg.ranges, limit=limit)
    seen = set(targets)
    if cfg.use_ip_list:
        for item in expand_ip_list(cfg.ip_list, limit=limit):
            if len(targets) >= limit:
                truncated = True
                break
            if item in seen:
                continue
            seen.add(item)
            targets.append(item)
    return targets, truncated


def chunked(seq: list, size: int):
    """按固定大小切片（生成器）。"""
    step = max(1, int(size))
    for i in range(0, len(seq), step):
        yield seq[i : i + step]


class SubnetScanner:
    """后台扫描器：收到 ``trigger()`` 就按当前配置分批探测一轮。

    - 「分批次」开启时：每批 ``batch_size`` 个地址，批间停 ``batch_interval`` 秒，
      等待可被 ``stop()`` 打断；关闭时一次性发完；
    - 连续多次 ``trigger()``（比如设置页一次保存了 5 个字段）**合并成一轮**：
      醒来后先静置一小段（``debounce``），再读最新配置；
    - 一轮进行中再次 ``trigger()`` 不会重入，本轮结束后只再补一轮。

    ``probe(host, port) -> bool`` 由调用方注入；``wait`` 可注入（测试用假等待）。
    """

    def __init__(
        self,
        probe: Callable[[str, Optional[int]], bool],
        get_config: Callable[[], SubnetScanConfig],
        *,
        log: Optional[Callable[[str], None]] = None,
        wait: Optional[Callable[[float], bool]] = None,
        debounce: float = 0.08,
    ) -> None:
        self._probe = probe
        self._get_config = get_config
        self._log = log or (lambda _msg: None)
        #: 等待批间隔：``wait(秒) -> bool``，True 表示"被叫停"。默认等 stop 事件，
        #: 这样 ``stop()`` 能立刻打断几十秒的长间隔；测试注入假等待即可。
        self._wait = wait or (lambda seconds: self._stop.wait(seconds))
        self._wait_injected = wait is not None
        self._debounce = max(0.0, float(debounce))
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._pending = False
        self._thread: Optional[threading.Thread] = None
        self._stats_lock = threading.Lock()
        self._stats = {
            "cycles": 0,
            "sent": 0,
            "last_targets": 0,
            "last_sent": 0,
            "last_batches": 0,
            "truncated": False,
            "last_ms": 0.0,
        }

    # ---- 生命周期 ----

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._wake.clear()
        with self._lock:
            self._pending = False
        self._thread = threading.Thread(
            target=self._run, name="linx-subnet-scan", daemon=True
        )
        self._thread.start()

    def stop(self, wait: float = 2.0) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=wait)
        self._thread = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def trigger(self) -> None:
        """请求尽快跑一轮（引擎刷新/启动/配置变更时调用）。多次触发会合并。"""
        with self._lock:
            self._pending = True
        self._wake.set()

    def stats(self) -> dict:
        with self._stats_lock:
            return dict(self._stats)

    # ---- 主循环 ----

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(timeout=1.0)
            if self._stop.is_set():
                break
            if not self._wake.is_set():
                continue
            # ★ 合并突发触发：设置页保存一次会连着改好几个字段，
            #   每个字段都会 trigger()；先让事件循环/调用方把字段写完再读配置，
            #   否则会按"半套配置"跑出多余的轮次。
            if self._debounce > 0 and not self._stop.wait(self._debounce):
                pass
            with self._lock:
                if not self._pending:
                    self._wake.clear()
                    continue
                self._pending = False
                self._wake.clear()
            if self._stop.is_set():
                break
            try:
                self.run_once()
            except Exception:                                # noqa: BLE001
                import logging

                logging.getLogger("linx.subnet").exception("网段探测一轮执行失败")

    def run_once(self) -> dict:
        """同步跑一轮（也供测试直接调）。返回本轮统计。"""
        cfg = self._get_config()
        targets, truncated = build_targets(cfg)
        if not targets:
            with self._stats_lock:
                self._stats.update(
                    last_targets=0, last_sent=0, last_batches=0,
                    truncated=truncated, last_ms=0.0,
                )
            return {"targets": 0, "sent": 0, "batches": 0, "truncated": truncated, "ms": 0.0}

        size = max(1, min(int(cfg.batch_size or DEFAULT_BATCH_SIZE), MAX_BATCH_SIZE))
        interval = max(MIN_BATCH_INTERVAL, float(cfg.batch_interval or 0.0))
        batches = list(chunked(targets, size)) if cfg.batch_enabled else [targets]
        t0 = time.monotonic()
        sent = done_batches = 0
        for index, batch in enumerate(batches):
            if self._stop.is_set():
                break
            for host, port in batch:
                try:
                    if self._probe(host, port):
                        sent += 1
                except Exception:                            # noqa: BLE001
                    pass
            done_batches += 1
            if cfg.batch_enabled and index < len(batches) - 1:
                if self._sleep_interruptible(interval):
                    break
        ms = (time.monotonic() - t0) * 1000.0
        with self._stats_lock:
            self._stats["cycles"] += 1
            self._stats["sent"] += sent
            self._stats["last_targets"] = len(targets)
            self._stats["last_sent"] = sent
            self._stats["last_batches"] = done_batches
            self._stats["truncated"] = truncated
            self._stats["last_ms"] = ms
        self._log(
            f"网段探测：本轮 {len(targets)} 个地址，分 {done_batches} 批发出 {sent} 个"
            + ("（超出上限，已截断）" if truncated else "")
        )
        return {
            "targets": len(targets),
            "sent": sent,
            "batches": done_batches,
            "truncated": truncated,
            "ms": ms,
        }

    def _sleep_interruptible(self, seconds: float) -> bool:
        """等待批间隔，返回 True 表示被 ``stop()`` 叫停。"""
        if seconds <= 0:
            return self._stop.is_set()
        return bool(self._wait(seconds))
