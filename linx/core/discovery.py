"""在线状态跟踪与好友列表视图。

IPMSG 的成员发现是"广播 + 应答"模型，本身**没有心跳**：

  * 对方正常退出 → 会发 ``BR_EXIT``，我们能立刻感知；
  * 对方崩溃 / 拔网线 / 断电 → 什么都不会发，我们必须靠**超时扫描**清理。

飞秋原版在这一点上表现不佳（掉线的好友会长期挂在列表里），
本复写用一个后台扫描线程补齐：超过 ``stale_timeout`` 秒没有收到任何
报文的对端会被标记为离线并通知 UI。

**但没有心跳就有另一个坑（§2.28）**：原版飞秋上线后只要没人跟它说话，
就**完全静默** —— 连它自己的"在线"都只靠启动那一次 ``BR_ENTRY`` 声明。
只靠入站报文喂 ``last_seen`` 的话，一个安安静静挂着的原版会在
``stale_timeout``（默认 180s）后被我们误判成离线，而它明明活得好好的
（此时给它发消息照样能收到）。所以 ：class:`PresenceTracker` 还负责
**定期重广播 ``BR_ENTRY``**（``refresh_callback``，即协议里的"刷新"）：
原版收到后会回 ``ANSENTRY``，我们就把它的 ``last_seen`` 续上了。
这等于拿"上线广播"当轮询 —— 每分钟一次，量级毫无压力。

另外负责一件事：**按主机名去重**。多网卡机器会对每个网卡广播一次，
列表里就会出现同一用户的多个条目——原版飞秋也有这个毛病。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Iterable, Optional

from ..model.peer import Peer
from ..protocol.constants import ABSENCE_STATES

log = logging.getLogger("linx.presence")


class PresenceTracker:
    """维护"谁在线"的判断，并给出可直接渲染的好友列表视图。"""

    def __init__(
        self,
        *,
        get_online_peers: Callable[[], list[Peer]],
        get_known_contacts: Callable[[], list[Peer]],
        sweep_interval: float = 20.0,
        stale_timeout: float = 180.0,
        heartbeat_interval: float = 60.0,
        on_offline: Optional[Callable[[Peer], None]] = None,
        refresh_callback: Optional[Callable[[], None]] = None,
    ) -> None:
        """
        :param get_online_peers: 取当前在线表的可调用对象（例如 ``engine.online_peers``）
        :param get_known_contacts: 取历史联系人的可调用对象
        :param stale_timeout: 超过该秒数未收到报文即判定离线
        :param heartbeat_interval: 每隔多少秒重广播一次上线（``refresh_callback``）；
            0 = 不做心跳
        :param on_offline: 判定离线时的回调
        :param refresh_callback: 定时重新广播上线的回调（None 表示不做心跳）
        """
        self._get_online = get_online_peers
        self._get_known = get_known_contacts
        self.sweep_interval = sweep_interval
        self.stale_timeout = stale_timeout
        self.heartbeat_interval = heartbeat_interval
        self.on_offline = on_offline
        self.refresh_callback = refresh_callback

        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.RLock()

        #: 已被我们判定为离线的 IP，避免重复回调
        self._declared_offline: set[str] = set()

        #: 下一次心跳的时刻（``time.time()`` 秒）
        self._next_beat = 0.0

        #: 最近一次判定的时间戳，供状态栏显示
        self.last_sweep = 0.0
        self.sweep_count = 0

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        # 启动时引擎自己会广播一次上线，心跳从下一个周期起算
        self._next_beat = time.time() + self.heartbeat_interval
        self._thread = threading.Thread(
            target=self._loop, name="linx-presence", daemon=True
        )
        self._thread.start()
        log.info(
            "在线状态跟踪已启动（%ss 扫描 / %ss 超时 / %ss 心跳）",
            self.sweep_interval, self.stale_timeout, self.heartbeat_interval,
        )

    def stop(self) -> None:
        self._stop.set()
        self._thread = None

    def _loop(self) -> None:
        while not self._stop.wait(self.sweep_interval):
            try:
                self.sweep_now()
            except Exception:  # noqa: BLE001
                log.exception("在线状态扫描失败")
            self._heartbeat()

    def _heartbeat(self) -> None:
        """到点就重广播一次上线 —— 拿对端的 ``ANSENTRY`` 续 ``last_seen``。

        这是"安静的原版被误判离线"的主修（§2.28）：IPMSG 生态没有心跳，
        我们不主动问，对方就永远不会再出声。
        """
        if self.refresh_callback is None or self.heartbeat_interval <= 0:
            return
        if time.time() < self._next_beat:
            return
        self._next_beat = time.time() + self.heartbeat_interval
        try:
            self.refresh_callback()
        except Exception:  # noqa: BLE001 - 心跳失败不影响扫描
            log.exception("重广播上线（心跳）失败")

    # ------------------------------------------------------------------
    # 扫描
    # ------------------------------------------------------------------

    def sweep_now(self) -> list[Peer]:
        """扫描一次。返回本次刚被判定为离线的对端列表。"""
        now = time.time()
        self.last_sweep = now
        self.sweep_count += 1

        gone: list[Peer] = []
        online = list(self._get_online())
        for peer in online:
            if peer.is_stale(self.stale_timeout):
                # ★★ 1.9.76（§2.231）：**同一个人换网络会留下多个 IP 条目**
                #   （虚机实测同时有 172.29.7.53 / 172.17.215.217 / 192.168.69.136）。
                #   老 IP 超时就被判"下线"，可人还在（新 IP 一直在发报文）——
                #   用户看到的就是"虚机明明在线，却收到它下线的提示"。
                #   只要同名同主机（或同 MAC）还有**活着**的 IP，就只静默摘掉这个
                #   过期条目，不报离线。
                if self._same_person_still_alive(peer, online):
                    try:
                        self._evict(peer)
                    except Exception:                        # noqa: BLE001
                        log.debug("移除过期 IP 失败", exc_info=True)
                    continue
                with self._lock:
                    if peer.ip in self._declared_offline:
                        continue
                    self._declared_offline.add(peer.ip)
                gone.append(peer)

        for peer in gone:
            # 从在线表里摘掉（引擎的 online_peers 直接反射协议服务的表）
            try:
                self._evict(peer)
            except Exception:  # noqa: BLE001
                log.debug("移除超时对端失败", exc_info=True)
            if self.on_offline:
                self.on_offline(peer)

        # 重新出现在线报文的对端要把标记清掉
        with self._lock:
            alive = {p.ip for p in self._get_online()}
            self._declared_offline &= alive

        return gone

    def _same_person_still_alive(self, peer: Peer, online: list[Peer]) -> bool:
        """同一个人是否还有**别的、没超时**的 IP 在线（§2.231）。"""
        name = (peer.name or "").strip().lower()
        host = (peer.host or "").strip().lower()
        if not name and not host:
            return False
        for other in online:
            if other.ip == peer.ip or other.is_stale(self.stale_timeout):
                continue
            if (name and (other.name or "").strip().lower() == name) or (
                host and (other.host or "").strip().lower() == host
            ):
                return True
        return False

    def _evict(self, peer: Peer) -> None:
        """把对端从协议服务的在线表里移除。"""
        # ★ 1.9.76（§2.231）：`get_online_peers` 传进来的是 `engine.online_peers`
        #   —— **方法在 engine 上，peers 表在 engine.service 上**。原来只查
        #   `getter.peers`，engine 没有这个属性 ⇒ 这条分支从来没生效，超时条目
        #   一直留在表里（只被塞进 `_declared_offline` 挡回调）。这里把
        #   `owner` / `owner.service` 都试一遍。
        getter = getattr(self._get_online, "__self__", None)
        for holder in (getter, getattr(getter, "service", None)):
            peers = getattr(holder, "peers", None)
            if isinstance(peers, dict):
                peers.pop(peer.ip, None)
                return
        # 兜底：直接调用引擎/服务提供的移除入口
        remover = getattr(self._get_online, "evict", None)
        if callable(remover):
            remover(peer.ip)

    def note_activity(self, ip: str) -> None:
        """收到任意报文时调用，撤销"已离线"标记。"""
        with self._lock:
            self._declared_offline.discard(ip)

    # ------------------------------------------------------------------
    # 列表视图
    # ------------------------------------------------------------------

    def grouped(
        self,
        *,
        keyword: str = "",
        sort_by: str = "name",
        show_offline: bool = True,
        dedupe_by_host: bool = True,
        local_groups: Optional[dict[str, str]] = None,
        auto_group: bool = True,
    ) -> list[tuple[str, list[Peer]]]:
        """返回 ``[(分组名, [对端...]), ...]``，可直接喂给树形控件。

        排序规则遵循飞秋"排序"菜单：用户名 / 主机名 / 登录名 / 组名 / IP。

        ``local_groups`` 是本地视图覆盖表 ``{ip: 组名}``：飞秋的
        "把好友移动到组 / 修改组名"只改本地视图（对端声明的组名改不动），
        所以这里优先查它。

        ``auto_group=False`` 时不做子分组，所有人平铺在 ``"我的好友"`` 下
        —— 对应右键菜单的「我的好友组下成员自动分组」取消勾选。
        """
        online = self._get_online()
        online_ips = {p.ip for p in online}

        pool: dict[str, Peer] = {}
        if show_offline:
            for p in self._get_known():
                pool[p.ip] = p
        for p in online:
            pool[p.ip] = p

        items = [p for p in pool.values() if p.matches(keyword)]
        if dedupe_by_host:
            items = _dedupe_by_host(items, online_ips)

        override = local_groups or {}
        buckets: dict[str, list[Peer]] = {}
        for peer in items:
            if auto_group:
                group = override.get(peer.ip) or peer.group or "我的好友"
            else:
                group = override.get(peer.ip) or "我的好友"
            buckets.setdefault(group, []).append(peer)

        for peers in buckets.values():
            peers.sort(key=lambda p: (p.ip not in online_ips, p.sort_key(sort_by)))

        # 分组本身也排序，但"我的好友"始终置顶
        def group_key(name: str) -> tuple[int, str]:
            return (0 if name == "我的好友" else 1, name)

        return [(name, buckets[name]) for name in sorted(buckets, key=group_key)]

    def absence_summary(self) -> dict[str, int]:
        """按状态统计在线人数，供状态栏显示。"""
        counts: dict[str, int] = {}
        for peer in self._get_online():
            label = ABSENCE_STATES.get(peer.absence, "其他")
            counts[label] = counts.get(label, 0) + 1
        return counts

    def online_count(self) -> int:
        return len(self._get_online())


# --------------------------------------------------------------------------
# 辅助
# --------------------------------------------------------------------------


def _dedupe_by_host(peers: Iterable[Peer], online_ips: set[str]) -> list[Peer]:
    """同一主机名只保留一条（优先在线、优先信息完整的）。

    多网卡机器会为每个地址广播一次；飞秋原版会因此显示重复条目。

    判定规则分两级，因为"同一台机器"不等于"同一个人"：

      1. 先按主机名分组（主机名为空的不参与归并，无法判断）；
      2. 组内若**只有一个非空用户名**，说明是同一用户的不同广播
         （可能有一条用户名是空的降级广播）-> 合并成一条；
         若出现多个不同的非空用户名，说明是多人共用一台机器 -> 按用户再分。
    """
    by_host: dict[str, list[Peer]] = {}
    standalone: list[Peer] = []
    for peer in peers:
        if peer.host:
            by_host.setdefault(peer.host, []).append(peer)
        else:
            standalone.append(peer)

    out: list[Peer] = list(standalone)
    for entries in by_host.values():
        names = {p.name for p in entries if p.name}
        if len(names) <= 1:
            # 同一用户：挑最好的一条
            best = entries[0]
            for peer in entries[1:]:
                if _better(peer, best, online_ips):
                    best = peer
            out.append(best)
        else:
            # 多人共用一台机器：按用户名分别归并
            buckets: dict[str, list[Peer]] = {}
            for peer in entries:
                buckets.setdefault(peer.name, []).append(peer)
            for group in buckets.values():
                best = group[0]
                for peer in group[1:]:
                    if _better(peer, best, online_ips):
                        best = peer
                out.append(best)
    return out


def _better(candidate: Peer, current: Peer, online_ips: set[str]) -> bool:
    """candidate 是否比 current 更值得保留。"""
    cand_online = candidate.ip in online_ips
    cur_online = current.ip in online_ips
    if cand_online != cur_online:
        return cand_online
    return _richness(candidate) > _richness(current)


def _richness(peer: Peer) -> int:
    """信息完整度打分，用于在重复条目中挑一条更"像样"的。"""
    score = 0
    if peer.name:
        score += 2
    if peer.host:
        score += 2
    if peer.login_name:
        score += 1
    if peer.signature:
        score += 1
    if peer.version:
        score += 1
    return score
