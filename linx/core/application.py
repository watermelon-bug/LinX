"""``LinxApp`` —— 引擎与界面之间的桥。

这一层存在的唯一理由是**线程**：引擎的回调跑在网络线程里，
而 Qt 控件只能在主线程被触碰。做法是把引擎回调转发成 Qt 信号，
Qt 会自动把跨线程的信号投递排队到接收者所在线程（``Qt.AutoConnection``）。

除此之外它还是应用级的"上帝对象"：

  * 持有 :class:`SettingsManager` / :class:`History` / :class:`LinxEngine`
  * 统一管理启动、停止、退出清理
  * 暴露给 UI 的一组语义化方法（发消息、发文件、改状态……）

UI 层只依赖本模块，不直接触碰 ``linx.net`` / ``linx.store``。
"""

from __future__ import annotations

import logging
import os
from collections import deque
from typing import Iterable, Optional

from PySide6.QtCore import QObject, QTimer, Signal

from .. import APP_DISPLAY_NAME, __version__
from ..core.discovery import PresenceTracker
from ..core.engine import EngineCallbacks, LinxEngine, resume_min_bytes
from ..model.message import Message, TransferTask
from ..model.peer import Peer
from ..net.port_diag import describe_bind_failure
from ..protocol.attachment import Attachment
from ..protocol.constants import DEFAULT_PORT
from ..store.config import Settings, SettingsManager
from ..store.history import History

log = logging.getLogger("linx.app")

#: 「已按新消息通知过」的 uid 缓存上限。只影响极老消息被重放时会不会
#: 再多弹一次通知，留 4096 条足够覆盖一次会话，又不会让集合无限增长。
_NOTIFY_UID_CACHE = 4096


class LinxApp(QObject):
    """应用主控（单例语义，由 ``main.py`` 创建）。"""

    # ---- 事件信号（全部在 Qt 主线程投递） ----
    peerOnline = Signal(object)          # Peer
    peerOffline = Signal(object)         # Peer
    peerUpdated = Signal(object)         # Peer
    peersChanged = Signal()              # 列表需要整体刷新
    messageReceived = Signal(object)     # Message
    messageUpdated = Signal(object)      # Message（状态变化）
    typingChanged = Signal(str, bool)    # peer_ip, typing
    chatOpenRequested = Signal(str)      # 对方双击我们，要弹出聊天窗（0x77）
    fileOffer = Signal(str, list, int)   # peer_ip, [Attachment], packet_no
    shareListChanged = Signal(str, list)  # peer_ip, [共享条目]（§2.83）
    shareError = Signal(str, str)        # peer_ip, 错误码（§2.84：要密码/密码错）
    groupsChanged = Signal()             # 群表变了（自动建群 / 群名改了，§2.82）
    groupInvite = Signal(object, str)    # 收到加群邀请（GroupInvite, 对方IP，§2.90）
    transferUpdated = Signal(object)     # TransferTask
    logged = Signal(str)                 # 一行日志/状态
    engineStarted = Signal()
    engineStopped = Signal()
    errorOccurred = Signal(str)          # 需要用户知晓的错误

    # ---- 应用级信号 ----
    selfAbsenceChanged = Signal(int)
    selfNameChanged = Signal(str)       # 新显示名（用户名→登录名），§2.113

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.settings_manager = SettingsManager()
        self.settings: Settings = self.settings_manager.settings
        # ★ 1.9.77（§2.232）：**语言要在任何窗口构造之前定下来**。
        #   环境变量优先（测试/CI 用 LINX_LANG 钉死语言），其次配置文件。
        from ..i18n import set_language

        _env = os.environ.get("LINX_LANG", "").strip().lower()
        set_language(_env or (self.settings.language or "zh"), notify=False)
        self.history = History()
        self._init_runtime()
        #: 截图提供者：``(callback, parent) -> bool``，由 UI 层（MainWindow）注入。
        #: core 层不能 import ui（§1 分层），所以走回调注入，见 :meth:`start_screenshot`。
        self.screenshot_provider = None
        #: ★ 1.9.22（§2.163）：已按「新消息」播报过的 IN 消息 uid。
        #: 内嵌图分块收齐后引擎会把**同一条**消息再 emit 一次（这次带上附件），
        #: 重放必须走 ``messageUpdated``，不能又当一条新消息通知一遍。
        self._notified_message_uids: set[str] = set()
        self._notified_message_order: deque[str] = deque()

    def start_screenshot(self, callback, parent=None, hide_window=None) -> bool:
        """「截一张图，交回给我」—— 聊天窗 / 群聊窗 / 多人对话共用（§2.151）。

        历史包袱：``multi_chat`` 里原本写的是
        ``handler = getattr(self.app, "start_screenshot", None)``，而**这个方法
        根本不存在** ⇒ 那颗截图按钮点了只会说"当前环境不支持截图"，是个假按钮。
        (§2.35 那条铁律：打包版没有控制台，"点了没反应"多半是压根没实现。)

        :param callback: ``callable(path: str)`` —— 截图落盘后的绝对路径。
        :param parent: 调用方窗口（遮罩的属主，可空）。
        :param hide_window: 「截图时隐藏当前窗口」要藏的那一个窗口。默认藏主窗；
            从聊天窗/群聊窗触发时要传**调用方自己**，否则截图里会带着那个窗口。
        :return: 有没有真的开始截图。UI 没起来 / 没有截图能力时返回 ``False``。
        """
        provider = self.screenshot_provider
        if provider is None:
            return False
        try:
            return bool(provider(callback, parent, hide_window))
        except Exception:                      # noqa: BLE001 - 槽异常不许静默
            log.exception("截图入口异常")
            return False

    def _init_runtime(self) -> None:
        """按**当前**配置装配引擎与在线状态跟踪器。

        注意这里必须可重入：:class:`LinxEngine` 在构造时就把端口等参数
        固化了（``self._port = int(settings.port or DEFAULT_PORT)``），
        而配置完全可能在构造之后、:meth:`start` 之前被改动
        （测试会换端口避开占用的 2425；用户在设置里改端口后重启也是同理）。
        因此 :meth:`start` 会比对端口并重建，避免"改了设置却没生效"。
        """
        self.engine = LinxEngine(
            self.settings, history=self.history, callbacks=self._build_callbacks()
        )
        self.presence = PresenceTracker(
            get_online_peers=self.engine.online_peers,
            get_known_contacts=self.engine.known_contacts,
            sweep_interval=20.0,
            stale_timeout=float(self.settings.offline_timeout or 180),
            on_offline=self._on_peer_timeout,
            # ★ 心跳（§2.28）：IPMSG 生态没有心跳，原版飞秋上线后只要没人
            #   跟它说话就完全静默 —— 只靠入站报文喂 last_seen，一个安安静静
            #   挂着的原版会在 180s 后被误判离线。定期重广播 BR_ENTRY，
            #   原版回 ANSENTRY，last_seen 就续上了。
            # ★ 诊断用：``LINX_NO_HEARTBEAT=1`` 关掉周期重广播（配合
            #   ``LINX_NO_ANNOUNCE=1`` 可模拟"广播被交换机隔离、只剩单播"的现场）。
            refresh_callback=(
                None
                if os.environ.get("LINX_NO_HEARTBEAT", "").strip().lower()
                in ("1", "true", "yes", "on")
                else self.engine.heartbeat
            ),
        )
        self._refresh_timer: Optional[QTimer] = None
        #: 检查「图片收不全」的定时器（§2.165）。收图走引擎的接收线程，
        #: 提示必须在 Qt 线程发信号，所以用一个很轻的 2 秒轮询兜这一件事。
        self._image_watch_timer: Optional[QTimer] = None

    # ------------------------------------------------------------------
    # 装配
    # ------------------------------------------------------------------

    def _build_callbacks(self) -> EngineCallbacks:
        """把引擎回调逐条接到 Qt 信号上。

        信号发射本身是线程安全的；Qt 会负责把槽调用排队到主线程。
        """
        return EngineCallbacks(
            peer_online=self._emit_peer_online,
            peer_offline=self._emit_peer_offline,
            peer_updated=self._emit_peer_updated,
            message=self._emit_message,
            typing=lambda ip, t: self.typingChanged.emit(ip, t),
            open_chat=lambda ip, _name: self.chatOpenRequested.emit(ip),
            file_offer=lambda ip, atts, pno: self.fileOffer.emit(ip, atts, pno),
            share_list=lambda ip, entries: self.shareListChanged.emit(ip, entries),
            share_error=lambda ip, code: self.shareError.emit(ip, code),
            groups_changed=self._on_groups_changed,
            group_invite=lambda inv, ip: self.groupInvite.emit(inv, ip),
            transfer=lambda task: self.transferUpdated.emit(task),
            log=self._emit_log,
            # 网络层/传输层自己已经写过文件了，这里只递状态栏，别再记一遍
            ui_log=lambda text: self.logged.emit(text),
        )

    def _emit_log(self, text: str) -> None:
        """引擎的"日志"消息：**既进状态栏，也进 ``linx.log``**。

        ★ 1.8.30 修的真事：以前这里是 ``log=lambda text: self.logged.emit(text)``
          —— 只丢给状态栏。而打包版没有控制台，状态栏那行只闪 6 秒，等于
          **什么证据都没留下**。用户按我说的去翻 ``linx.log``，看到的是空的
          （日志里只有 ``linx.service`` 自己那几行），于是整轮判断全落空。
          网络层的 ``Service.log()`` 一直是双写，唯独引擎这一路漏了。
        """
        log.info(text)
        self.logged.emit(text)

    def _on_groups_changed(self, group: dict) -> None:
        """群表变了（自动建群 / 群名改了）⇒ 立刻落盘并通知界面（§2.82）。

        为什么必须在这里落盘：群表存在 ``settings.chat_groups`` 里，而
        ``SettingsManager`` 只挂在 app 上，引擎手里只有 Settings 对象。
        不在这接一下，自动建的群重启就没了 —— 表现是"昨天还收得到的群，
        今天变成两条互不相干的私聊"。
        """
        self.settings_manager.update(
            chat_groups=[dict(g) for g in self.settings.chat_groups]
        )
        self.groupsChanged.emit()

    def _emit_peer_online(self, peer: Peer) -> None:
        self.presence.note_activity(peer.ip)
        self.peerOnline.emit(peer)
        self.peersChanged.emit()

    def _emit_peer_offline(self, peer: Peer) -> None:
        self.peerOffline.emit(peer)
        self.peersChanged.emit()

    def _emit_peer_updated(self, peer: Peer) -> None:
        self.presence.note_activity(peer.ip)
        self.peerUpdated.emit(peer)
        self.peersChanged.emit()

    def _emit_message(self, msg: Message) -> None:
        """把引擎的 ``message`` 回调分流到两个 Qt 信号。

        ★ 1.9.22（§2.163）：**只看 direction 不够**。内嵌图片分块收齐后，
        引擎会把那条**已经播报过**的 IN 消息再 emit 一次（把附件挂上去）。
        以前这次重放又走 ``messageReceived`` ⇒ ① 主窗群消息分支再弹一条
        ``[文件] xxx.bmp`` 通知；② 群聊窗 ``append_message`` 见同 uid 直接
        return，图片块补不进去，用户只看到一行接收时间（v167 真机）。
        这里按 uid 记住「已当新消息播报过」的 IN 消息：后续重放一律改投
        ``messageUpdated`` —— 主窗只刷新窗口、不弹通知，群窗把图片块补上。

        OUT 方向维持原样（状态刷新本来就走 ``messageUpdated``）。
        """
        if msg.direction.value != "in":
            self.messageUpdated.emit(msg)
            return
        if msg.uid in self._notified_message_uids:
            self.messageUpdated.emit(msg)
            return
        self._notified_message_uids.add(msg.uid)
        self._notified_message_order.append(msg.uid)
        while len(self._notified_message_order) > _NOTIFY_UID_CACHE:
            self._notified_message_uids.discard(
                self._notified_message_order.popleft()
            )
        self.messageReceived.emit(msg)

    def _on_peer_timeout(self, peer: Peer) -> None:
        """超时判定离线（对方没发 BR_EXIT 的情况）。"""
        self.logged.emit(f"{peer.display_name} 超时未响应，已标记离线")
        self.peerOffline.emit(peer)
        self.peersChanged.emit()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def start(self) -> bool:
        """启动引擎。端口被占用等致命错误通过信号上报，返回是否成功。"""
        # 引擎把端口固化在构造期，这里按当前配置校验一次：
        # 若 __init__ 之后有人改过端口（测试换端口 / 启动前改设置），就重建。
        if not self.engine.is_running and self.engine.port != int(
            self.settings.port or DEFAULT_PORT
        ):
            log.info(
                "端口配置已变更（%s → %s），重建引擎", self.engine.port, self.settings.port
            )
            self._init_runtime()

        try:
            self.engine.start()
        except OSError as exc:
            # ★ 别把 10013 也说成"被占用"：那会让用户去关飞秋，关完照样起不来。
            #   Windows 上 10013 绝大多数是「端口落在系统保留段」
            #   （hns + winnat 从动态端口范围里切走的，见 net/port_diag.py）。
            hint = describe_bind_failure(
                exc,
                int(self.settings.port or DEFAULT_PORT),
                app_name=APP_DISPLAY_NAME,
            )
            log.error(hint)
            self.errorOccurred.emit(hint)
            return False

        self.presence.start()
        self._schedule_refresh()
        self._schedule_image_watch()
        self.engineStarted.emit()
        self.logged.emit(f"{APP_DISPLAY_NAME} v{__version__} 已启动")
        return True

    def prepare_restart(self) -> None:
        """重启前：停引擎并**关掉数据库**，把 SQLite 锁彻底交给新实例。

        ★★ 1.9.95（§2.259）：只 ``stop()`` 不关库的话，新实例一上来
        ``History()`` 就要建表，拿不到写锁 → ``database is locked``（默认等
        5 秒后抛）→ 卡在错误框里；旧实例又等不到握手标记 ⇒ 两边一起卡死，
        用户看到的就是"旧程序没了、新窗口没有"（2026-12-07 实测根因）。
        """
        self.stop(persist_settings=True)
        try:
            self.history.close()
        except Exception:                                    # noqa: BLE001
            log.exception("重启前关闭数据库失败（新实例可能撞锁）")

    def cancel_restart(self) -> bool:
        """重启失败回滚：重开数据库 → 重建引擎 → 重新监听端口。

        ★ 1.9.96（§2.260）：回滚**不允许静默半途而废**。``reopen()`` 万一失败
        （库被删/被别的进程占着），旧实现直接 return False，引擎就一直是停的
        —— 界面还在，飞秋发消息却永远失败（用户 2026-12-09 实测）。现在退一步
        新建 History 并重建引擎绑定，尽量把服务拉回来；只有连这步都失败才放弃，
        由调用方明确告知用户"退出重开"。
        """
        try:
            self.history.reopen()
        except Exception:                                    # noqa: BLE001
            log.exception("重启回滚：原地重开数据库失败，尝试重建 History 与引擎")
            try:
                path = getattr(self.history, "path", "") or None
                self.history = History(path)
                self._init_runtime()        # 引擎持有 history 引用，必须重建
            except Exception:                                # noqa: BLE001
                log.exception("重启回滚：重建数据库/引擎失败，引擎保持停止")
                return False
        return self.start()

    def stop(self, *, persist_settings: bool = True) -> None:
        self.presence.stop()
        if self._refresh_timer is not None:
            self._refresh_timer.stop()
            self._refresh_timer = None
        if self._image_watch_timer is not None:
            self._image_watch_timer.stop()
            self._image_watch_timer = None
        self.engine.stop()
        if persist_settings:
            self.settings_manager.flush()
        self.engineStopped.emit()

    def reset_all_data(self) -> tuple[bool, str]:
        """清空**聊天记录 / 群 / 共享设置**，把程序恢复成"刚装好"的数据状态。

        ★ 1.9.64（§2.218）：用户要求「重置应用」——清空所有聊天记录和群信息、
        共享信息等，恢复成干净状态。

        顺序：
        1. ``shutdown()`` —— 停引擎（释放套接字与 SQLite 句柄）再关库；
        2. 删 ``linx.db`` 连同 ``-wal`` / ``-shm``（只删主库会让最近的记录
           在下次启动时"复活"，§2.9 踩过）；
        3. 清共享设置（``share_enabled`` / ``share_items`` / ``share_dir``）——
           这几项存在 ``settings.json`` 里，不在库里，光删库清不掉。

        **重启进程由调用方负责**（删完还要拉起新的），所以这里只做数据清理，
        并把"哪一步没成功"如实返回，绝不吞异常。

        :return: ``(是否全部成功, 说明文字)``
        """
        problems: list[str] = []
        db = str(getattr(self.history, "path", "") or "")
        try:
            self.shutdown(persist_settings=True)
        except Exception as exc:                             # noqa: BLE001
            problems.append(f"停止引擎失败：{exc}")

        removed = 0
        for suffix in ("", "-wal", "-shm"):
            path = db + suffix
            if not path or not os.path.exists(path):
                continue
            try:
                os.remove(path)
                removed += 1
            except OSError as exc:
                problems.append(f"删除 {os.path.basename(path)} 失败：{exc}")

        try:
            settings = self.settings
            settings.share_enabled = False
            settings.share_items = []
            settings.share_dir = ""
            self.settings_manager.flush()
        except Exception as exc:                             # noqa: BLE001
            problems.append(f"清空共享设置失败：{exc}")

        if problems:
            return False, "；".join(problems)
        return True, f"已删除 {removed} 个数据库文件，共享设置已清空"

    def shutdown(self, *, persist_settings: bool = True) -> None:
        """退出前的完整清理：停引擎、落盘、关数据库。

        :param persist_settings: 是否把内存里的设置写回配置文件。
            **命令行接口必须传 ``False``** —— 它用 ``--port`` / ``--name`` 做
            "本次运行"的临时覆盖，一旦落盘就变成用户的永久配置，
            下次图形界面会监听一个没人用的端口（``在线数 0`` 且毫无提示）。
            详见 ``main.run_command`` 里的注释。
        """
        try:
            self.stop(persist_settings=persist_settings)
        finally:
            try:
                self.history.close()
            except Exception:  # noqa: BLE001
                log.exception("关闭数据库失败")

    def _schedule_refresh(self) -> None:
        interval = int(self.settings.refresh_interval or 0)
        if interval <= 0:
            return
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(interval * 1000)
        self._refresh_timer.timeout.connect(self.refresh)
        self._refresh_timer.start()

    #: 「图片收不全」检查间隔（毫秒）。**不能太慢**：用户看到空白消息时
    #: 提示要紧接着来；也不能太快，免得对端补发还在路上就误报。
    IMAGE_WATCH_MS = 2000
    #: 多久没有新块算「收不全」（秒）。原版补发是一轮一轮来的，间隔很短，
    #: 6 秒足够把"补发还在路上"排除掉。
    IMAGE_STALL_IDLE = 20.0

    def _schedule_image_watch(self) -> None:
        """起一个轻量定时器，盯「图片收不全」（§2.165）。

        以前一张图丢一块就永远凑不满，界面上只留下一条空白消息，用户和日志
        都没有线索。收块发生在引擎的接收线程，**提示必须回到 Qt 线程发**，
        所以这里用定时器把判断搬回主线程，而不是在回调里直接碰界面。
        """
        if self._image_watch_timer is not None:
            return
        timer = QTimer(self)
        timer.setInterval(self.IMAGE_WATCH_MS)
        timer.timeout.connect(self._check_incomplete_images)
        timer.start()
        self._image_watch_timer = timer

    def _check_incomplete_images(self) -> None:
        """收不全的图 → 在聊天窗里留一条明确提示（每单只报一次）。"""
        engine = getattr(self, "engine", None)
        check = getattr(engine, "expire_incomplete_images", None)
        if check is None:
            return
        try:
            check(self.IMAGE_STALL_IDLE)
        except Exception:  # noqa: BLE001 - 诊断功能不许影响主流程
            log.exception("检查未收齐的图片失败")

    # ------------------------------------------------------------------
    # 身份 / 状态
    # ------------------------------------------------------------------

    def set_user_name(self, name: str) -> None:
        """改用户名（昵称）并立刻广播（对应 IPMSG_BR_ABSENCE 的改名用法）。

        ★ 1.8.24（§2.113）：**允许传空串** —— 空表示"没设昵称"，报文和界面
        一律回落到系统登录名（``Settings.display_name``），与原版一致。
        改完发 :attr:`selfNameChanged`，主窗头部 / 好友树「自己」/ 托盘 /
        标题栏 / 状态栏都会跟着刷。

        以前这里有两个坑，叠在一起就是用户报的"设了用户名，自己看自己还是
        登录名"：① ``if not name`` 直接 return ⇒ 想清空昵称根本没门；
        ② 设置对话框走的是 ``update_settings(user_name=…)``，那条路**只写
        配置文件**，既不更新 ``service.user_name``（广播里还是老名字），也不
        通知任何界面刷新 —— 于是文件里是"复刻秋"、界面上还是登录名。
        """
        name = (name or "").strip()
        shown = name or self.settings.login_name
        if name == self.settings.user_name and shown == self.engine.service.user_name:
            return
        self.settings_manager.update(user_name=name)
        self.engine.service.user_name = shown
        # 改名立刻让全网看到 —— BR_ABSENCE 本身就是 IPMSG 的改名广播
        self.engine.service.set_absence(
            int(self.settings.absence), self.settings.signature
        )
        self.selfNameChanged.emit(shown)

    def set_absence(self, absence: int, signature: Optional[str] = None) -> None:
        """切换在线状态（10 种，见 ABSENCE_STATES）。"""
        self.engine.set_absence(absence, signature)
        self.settings_manager.update(
            absence=absence,
            signature=self.settings.signature,
        )
        self.selfAbsenceChanged.emit(absence)

    def set_signature(self, signature: str) -> None:
        self.set_absence(int(self.settings.absence), signature)

    def refresh(self, clear: bool = False) -> None:
        """刷新在线列表。"""
        self.engine.refresh(clear=clear)
        self.peersChanged.emit()

    def add_subnet(self, address: str) -> str:
        """增加其他网段好友（单 IP 或 起-止 范围），持久化并立即触发探测。"""
        text = self.engine.add_subnet(address)
        self.settings_manager.update(extra_subnets=list(self.settings.extra_subnets))
        try:
            self.settings_manager.flush()
        except Exception:                                    # noqa: BLE001
            log.exception("保存网段设置失败")
        return text

    def remove_subnet(self, address: str) -> bool:
        removed = self.engine.remove_subnet(address)
        if removed:
            self.settings_manager.update(extra_subnets=list(self.settings.extra_subnets))
            try:
                self.settings_manager.flush()
            except Exception:                                # noqa: BLE001
                log.exception("保存网段设置失败")
        return removed

    @property
    def port(self) -> int:
        return self.engine.port

    # ------------------------------------------------------------------
    # 消息
    # ------------------------------------------------------------------

    def send_text(self, peer_ip: str, text: str) -> Optional[Message]:
        text = text.rstrip()
        if not text:
            return None
        return self.engine.send_text(peer_ip, text)

    def send_knock(self, peer_ip: str) -> Optional[Message]:
        return self.engine.send_knock(peer_ip)

    def send_files(self, peer_ip: str, paths: Iterable[str], text: str = ""):
        return self.engine.send_files(peer_ip, paths, text)

    def send_image(self, peer_ip: str, path: str):
        """发送内嵌图片（截图）：收端自动接收并在聊天框里直接显示（§2.14）。"""
        return self.engine.send_image(peer_ip, path)

    def send_group_image(self, group_id: str, path: str):
        """群聊内嵌图片：**群通道占位 + 单播分块**（§2.157）。

        ★ 不能拿 :meth:`send_image` 逐人代替 —— 那是单聊形状，原版群窗
        收不到（没有槽位），只会在单聊窗里凭空多一条。
        """
        return self.engine.send_group_image(group_id, path)

    def notify_typing(self, peer_ip: str, typing: bool) -> None:
        self.engine.send_typing(peer_ip, typing)

    def accept_files(
        self,
        peer_ip: str,
        attachments: list[Attachment],
        packet_no: int = 0,
        *,
        save_dir: Optional[str] = None,
    ):
        """接受文件邀约。``save_dir`` 给了就是「另存到…」那个目录。"""
        return self.engine.accept_files(
            peer_ip, attachments, packet_no=packet_no, save_dir=save_dir
        )

    def reject_files(self, peer_ip: str, attachments: list[Attachment], packet_no: int = 0) -> None:
        self.engine.reject_files(peer_ip, attachments, packet_no)

    def cancel_transfer(self, uid: str) -> None:
        self.engine.cancel_transfer(uid)

    def resend_transfer(self, uid: str) -> None:
        self.engine.resend_files(uid)

    # ---- 限速（原版「文件传送监视」窗的「应用限速值」）----

    @property
    def send_speed_limit(self) -> int:
        return self.engine.send_speed_limit

    def set_send_speed_limit(self, limit: int) -> int:
        """把限速值应用到正在跑的发送任务上，并记住它。

        先让引擎生效（立刻作用到正在传输的连接），再写配置 —— 顺序反过来的话，
        写配置触发的那个"重新应用"钩子会把值再刷一遍，虽然幂等，但日志会响两次。
        """
        value = self.engine.set_send_speed_limit(limit, persist=False)
        self.update_settings(send_speed_limit=value)
        return value

    # ------------------------------------------------------------------
    # 查询（供 UI 直接调用）
    # ------------------------------------------------------------------

    def grouped_peers(self, keyword: str = "", sort_by: str = "name"):
        # 与飞秋一致：**离线好友不出现在列表里**（对方一下线就消失）。
        # 历史联系人仍留在库里（聊天记录、备注都还在），只是不再展示。
        return self.presence.grouped(
            keyword=keyword,
            sort_by=sort_by,
            show_offline=False,
            dedupe_by_host=bool(self.settings.dedupe_by_host),
            local_groups=dict(self.settings.local_groups or {}),
            auto_group=bool(self.settings.auto_group),
        )

    # ------------------------------------------------------------------
    # 本地视图分组（飞秋的"把好友移动到组 / 新建组 / 修改组名"）
    # ------------------------------------------------------------------

    def known_group_names(self) -> list[str]:
        """当前视图里出现过的组名，供"把好友移动到组"子菜单填充。"""
        names: set[str] = set(self.settings.local_groups.values())
        for _group, peers in self.grouped_peers():
            for peer in peers:
                names.add(peer.group or "我的好友")
        names.discard("我的好友")
        return sorted(names)

    def set_peer_group(self, ip: str, group: str) -> None:
        """把某个好友移入本地分组（空串 = 移出，回落到对端声明的组名）。"""
        mapping = dict(self.settings.local_groups or {})
        if group and group != "我的好友":
            mapping[ip] = group
        else:
            mapping.pop(ip, None)
        self.update_settings(local_groups=mapping)

    def rename_local_group(self, old: str, new: str) -> None:
        """重命名本地分组（只改本地视图）。"""
        new = (new or "").strip()
        if not new or new == old:
            return
        mapping = {
            ip: (new if name == old else name)
            for ip, name in (self.settings.local_groups or {}).items()
        }
        self.update_settings(local_groups=mapping)

    def peer(self, ip: str) -> Optional[Peer]:
        return self.engine.get_peer(ip)

    def is_online(self, ip: str) -> bool:
        return self.engine.is_online(ip)

    def is_self(self, ip: str) -> bool:
        """这个 IP 是不是**本机**（§2.187「和自己对话」窗的分流依据）。"""
        return bool(self.engine.is_self(ip))

    def conversation(self, peer_ip: str):
        return self.engine.conversation(peer_ip)

    def active_transfers(self) -> list[TransferTask]:
        return self.engine.active_transfers()

    def all_transfers(self) -> list[TransferTask]:
        return self.engine.all_transfers()

    def stats(self) -> dict[str, int]:
        return self.engine.stats()

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------

    def update_settings(self, **kwargs) -> None:
        """改配置：写入管理器并**立刻落盘**，部分项需要马上生效。

        ★★ 1.9.74（§2.228）：以前只 `update()`，它走的是**防抖**保存
        （`threading.Timer(_autosave_delay)`）。进程被强杀（任务管理器、崩溃、
        自动化脚本里的 `taskkill`）时那次写盘就**没发生过** —— 用户实测：
        勾上「主面板自动停靠隐藏」→ 程序被结束 → 再打开，功能"没了"。
        用户点一下就该落一次盘：这个入口只被 25 处界面动作调用，不在热路径上。
        """
        self.settings_manager.update(**kwargs)
        try:
            self.settings_manager.flush()
        except Exception:                                    # noqa: BLE001
            log.exception("配置落盘失败（内存里已生效）")
        # 「保存聊天记录」开关即时生效（§2.33）：关了就不再写库
        if "save_history" in kwargs:
            self.history.record_enabled = bool(self.settings.save_history)
        # ★ 1.8.24（§2.113）：用户名必须同步到协议层 + 通知界面。
        #   只写配置文件 = "下次启动才生效"，用户当场看不到任何变化，
        #   而广播里还是老名字（对端列表也不变）—— 这就是"改了没反应"。
        #   正常入口是 set_user_name()，这里兜住其它直接调本方法的路径。
        if "user_name" in kwargs:
            shown = self.settings.display_name
            if self.engine.service.user_name != shown:
                self.engine.service.user_name = shown
                self.engine.service.set_absence(
                    int(self.settings.absence), self.settings.signature
                )
            self.selfNameChanged.emit(shown)

        # ★ 1.9.77（§2.232）：切语言要**立即生效**（设置页里刚点完就能看到），
        #   落盘由下面的 flush 负责。
        if "language" in kwargs:
            from ..i18n import set_language

            set_language(str(kwargs["language"] or "zh"))

        if "download_dir" in kwargs:
            os.makedirs(self.settings.download_dir, exist_ok=True)
        if "offline_timeout" in kwargs:
            self.presence.stale_timeout = float(self.settings.offline_timeout or 180)
            self.presence.sweep_interval = max(5.0, self.presence.stale_timeout / 9.0)
        if "refresh_interval" in kwargs:
            if self._refresh_timer is not None:
                self._refresh_timer.stop()
                self._refresh_timer = None
            self._schedule_refresh()
        if "signature" in kwargs or "absence" in kwargs:
            self.engine.service.signature = self.settings.signature
            self.engine.service.set_absence(int(self.settings.absence), self.settings.signature)
        if "auto_reply_text" in kwargs or "use_auto_reply" in kwargs:
            self.engine.service.auto_reply = (
                self.settings.auto_reply_text if self.settings.use_auto_reply else ""
            )
        # ★ 1.10.15：网段好友设置改了 → 扫描器按新配置尽快跑一轮
        if any(k.startswith("subnet_") or k == "extra_subnets" for k in kwargs):
            self.engine.reload_subnets()
        if "send_speed_limit" in kwargs:
            self.engine.file_server.set_rate_limit(self.settings.send_speed_limit)
        if "resume_threshold_kb" in kwargs:
            self.engine.file_receiver.resume_min_bytes = resume_min_bytes(self.settings)

    def export_settings(self, target: str) -> None:
        self.settings_manager.export_json(target)

    def import_settings(self, source: str) -> None:
        self.settings_manager.import_json(source)
        s = self.settings
        # §2.113：SenderName 是"用户名→登录名"，不是裸的 user_name（可能为空）
        self.engine.service.user_name = s.display_name
        self.engine.service.login_name = s.login_name
        self.engine.service.group = s.group
        self.engine.service.signature = s.signature
        self.engine.service.auto_reply = s.auto_reply_text if s.use_auto_reply else ""
        # 导入的配置要立刻作用到正在跑的引擎上，否则"导入完还得重启"。
        self.engine.file_server.set_rate_limit(s.send_speed_limit)
        self.engine.file_receiver.resume_min_bytes = resume_min_bytes(s)

    def backup_history(self, target: str) -> None:
        self.engine.backup_data(target)

    def restore_history(self, source: str) -> None:
        self.engine.restore_data(source)
