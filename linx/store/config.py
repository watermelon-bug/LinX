"""配置持久化。

**工作目录（绿色版优先）**：配置与数据默认都落在**可执行文件所在的目录**
（§2.77）—— 拷走整个文件夹就是完整迁移，卸载不留垃圾。判定顺序：

1. 环境变量 ``LINX_HOME`` —— 显式指定，最高优先级（测试/脚本靠它重定向）；
2. 打包运行（``sys.frozen``）且该目录**可写** ⇒ 用它（exe 所在目录）；
3. 源码运行且工程根有 ``linx.portable`` 这个空标记文件 ⇒ 用工程根；
4. 以上都不成立（老版本升级前的常规情形、装了 ``Program Files`` 被 UAC 拦、
   绿色包装在只读盘/压缩包里）⇒ 回落到各平台的用户目录：
   - Windows: ``%APPDATA%\\LinX``（配置）/ ``%LOCALAPPDATA%\\LinX``（数据）
   - macOS:   ``~/Library/Application Support/LinX``
   - Linux:   ``$XDG_CONFIG_HOME/linx`` / ``$XDG_DATA_HOME/linx``

2026-12-05 起按用户要求**不再**从老目录复制 ``settings.json`` / ``linx.db``；
新包第一次启动是干净的，旧聊天记录留在原位置，需要时自行备份/导入。

设计取舍：飞秋把配置写进注册表（因此它有个"配置保存注册表时有效"的备份提示），
跨平台复写改用 JSON 文件，天然可备份、可迁移、可版本控制。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import tempfile
import threading
from dataclasses import MISSING, asdict, dataclass, field, fields
from typing import Any, Optional

log = logging.getLogger(__name__)

APP_NAME = "LinX"

#: 产品中文名（2026-11-18 改名：FeiQ-Py/秋秋2026版 → 邻讯/LinX）
APP_DISPLAY_NAME = "邻讯"

#: ★ 改名前的身份（**只读不写**）：用来把老用户的数据原地搬过来，一处都不许丢。
#: 老版本把配置放在 ``%APPDATA%\FeiQ-Py``、数据库放在 ``%LOCALAPPDATA%\FeiQ-Py``，
#: 绿色版目录里则是 ``settings.json`` + ``feiq.db``。
OLD_APP_NAME = "FeiQ-Py"
OLD_APP_ID = "feiq-py"
OLD_HOME_ENV = "FEIQ_PY_HOME"
OLD_PORTABLE_MARKER = "feiq-py.portable"
OLD_DB_NAME = "feiq.db"

#: 显式指定工作目录的环境变量（设了就不再看平台目录）
HOME_ENV = "LINX_HOME"

#: 源码运行时的"绿色版"标记文件（放在工程根，内容无所谓，存在即生效）
PORTABLE_MARKER = "linx.portable"

#: 从老位置的平台目录复制过来的文件（main.py 启动后写进日志）
MIGRATED_FILES: list[str] = []


def app_dir() -> str:
    """返回**可执行文件所在的目录**（源码运行时是工程根）。

    打包后 ``sys.executable`` 就是用户双击的那个 exe；PyInstaller 的
    onedir/onefile 两种模式都不影响它（``sys._MEIPASS`` 才是解包临时目录，
    数据**绝不能**往那里写 —— onefile 退出即删）。
    """
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    # linx/store/config.py → 往上三层 = 工程根（main.py 所在目录）
    return os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )


def _is_writable(path: str) -> bool:
    """目录能不能真的写进去（Green/Program Files/UAC 虚拟化都得实测）。"""
    if path in _WRITABLE_CACHE:
        return _WRITABLE_CACHE[path]
    try:
        os.makedirs(path, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path, prefix=".linx-w-", suffix=".tmp")
        os.close(fd)
        os.remove(tmp)
    except OSError:
        _WRITABLE_CACHE[path] = False
        return False
    _WRITABLE_CACHE[path] = True
    return True


_WRITABLE_CACHE: dict[str, bool] = {}

#: 便携目录的判定结果缓存（``None`` = 判定过、结论是"用平台目录"）
_HOME_CACHE: dict[str, Optional[str]] = {}

#: 已经做过"老数据搬家"的目标目录
_MIGRATED: set[str] = set()

#: ★ 1.9.98：绿色版"运行时产生"的条目全部收进这个子目录，
#: 让 exe 目录只剩下发版时的四样东西（_internal / skins / LinX.exe / settings.json）。
DATA_SUBDIR_NAME = "data"

#: 首次升级时要从 exe 根目录搬进 ``data/`` 的运行期条目。
#: **故意不包含 settings.json** —— 那是随包发布的，用户要能直接看到/备份。
_RUNTIME_ENTRIES: tuple[str, ...] = (
    "linx.db", "linx.db-shm", "linx.db-wal",
    "linx.log", "linx-crash.log",
    "unknown_cmd", "qss",
    "Received Files", "接收文件",
    "linx-images", "images",
)

_DATA_DIR_CACHE: dict[str, str] = {}


def _reset_home_cache() -> None:
    """清空判定缓存（测试与运行期改了 ``LINX_HOME`` 时用）。"""
    _WRITABLE_CACHE.clear()
    _HOME_CACHE.clear()
    _MIGRATED.clear()
    _DATA_DIR_CACHE.clear()
    _IMAGE_DIR_CACHE.clear()


def _portable_home() -> Optional[str]:
    """返回绿色版工作目录；不适用/不可写时返回 ``None``。"""
    # ★ 1.9.0：新变量 ``LINX_HOME`` 优先；老脚本/老快捷方式里的
    #   ``FEIQ_PY_HOME`` 仍然认（改名不该让人手上一堆脚本全失效）。
    forced = (
        os.environ.get(HOME_ENV, "").strip()
        or os.environ.get(OLD_HOME_ENV, "").strip()
    )
    frozen = bool(getattr(sys, "frozen", False))
    base = app_dir()
    # 缓存键要把"判定依据"一起带上：测试里会临时 patch sys.frozen / 环境变量，
    # 只按目录缓存会让后一个用例读到前一个的结论。
    key = f"{forced}|{frozen}|{base}"
    if key in _HOME_CACHE:
        return _HOME_CACHE[key]

    result: Optional[str] = None
    if forced:
        # 显式指定：即便目录还不存在也照用（_is_writable 会建）
        if _is_writable(forced):
            result = os.path.abspath(forced)
    elif frozen or os.path.exists(os.path.join(base, PORTABLE_MARKER)) or os.path.exists(
        os.path.join(base, OLD_PORTABLE_MARKER)
    ):
        if _is_writable(base):
            result = base
    _HOME_CACHE[key] = result
    return result


def _platform_config_dir() -> str:
    """平台约定的配置目录（绿色版不可用时的兜底）。"""
    if sys.platform.startswith("win"):
        base = os.environ.get("APPDATA") or os.path.expanduser("~\\AppData\\Roaming")
        path = os.path.join(base, APP_NAME)
    elif sys.platform == "darwin":
        path = os.path.expanduser(f"~/Library/Application Support/{APP_NAME}")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
        path = os.path.join(base, "linx")
    os.makedirs(path, exist_ok=True)
    return path


def _platform_data_dir() -> str:
    """平台约定的数据目录（绿色版不可用时的兜底）。

    ★ 三个平台各写一句，**不要**在末尾统一 `os.path.join(base, ...)`：
    macOS 的 base 已经带 ``LinX`` 了，再拼一次会变成
    ``~/Library/Application Support/LinX/linx`` —— 配置和数据分裂到
    两个目录（§2.45 审计时被 `test_macos_uses_library_application_support`
    逮到）。
    """
    if sys.platform.startswith("win"):
        base = os.environ.get("LOCALAPPDATA") or _platform_config_dir()
        path = os.path.join(base, APP_NAME)
    elif sys.platform == "darwin":
        path = os.path.expanduser(f"~/Library/Application Support/{APP_NAME}")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
        path = os.path.join(base, "linx")
    os.makedirs(path, exist_ok=True)
    return path


def _copy_once(src: str, dst: str) -> bool:
    """源存在且目标不存在时复制一份；返回是否真的复制了。"""
    if os.path.exists(dst) or not os.path.exists(src):
        return False
    try:
        shutil.copy2(src, dst)
    except OSError:
        return False
    MIGRATED_FILES.append(src)
    return True


def _legacy_platform_config_dir() -> Optional[str]:
    """改名**前**的配置目录（``FeiQ-Py``）。不存在就返回 ``None``。"""
    if sys.platform.startswith("win"):
        base = os.environ.get("APPDATA") or os.path.expanduser("~\\AppData\\Roaming")
        path = os.path.join(base, OLD_APP_NAME)
    elif sys.platform == "darwin":
        path = os.path.expanduser(f"~/Library/Application Support/{OLD_APP_NAME}")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
        path = os.path.join(base, OLD_APP_ID)
    return path if os.path.isdir(path) else None


def _legacy_platform_data_dir() -> Optional[str]:
    """改名**前**的数据目录（``FeiQ-Py``）。不存在就返回 ``None``。"""
    if sys.platform.startswith("win"):
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") \
            or os.path.expanduser("~\\AppData\\Local")
        path = os.path.join(base, OLD_APP_NAME)
    elif sys.platform == "darwin":
        path = os.path.expanduser(f"~/Library/Application Support/{OLD_APP_NAME}")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
        path = os.path.join(base, OLD_APP_ID)
    return path if os.path.isdir(path) else None


def _migrate_db_name(dest: str) -> None:
    """把同一个目录里的老库 ``feiq.db`` 搬成 ``linx.db``（1.9.0 改名）。

    ★ 只复制、不删除也不改名源文件 —— ``feiq.db`` 里是用户真实的聊天记录，
    留一份在旧名下可以整体回退。WAL 里可能还有没 checkpoint 的记录，
    必须一起带（只拷主库会让用户看到"最近的聊天记录没了"）。

    ★ 走 SQLite 的 ``backup()`` 而不是 `shutil.copy2`：源库可能正被另一个
    进程（老版本还在跑）打开着，直接拷贝会拿到半截页。backup() 由 SQLite
    自己保证一致性快照。
    """
    old = os.path.join(dest, OLD_DB_NAME)
    new = os.path.join(dest, "linx.db")
    if os.path.exists(new) or not os.path.exists(old):
        return
    try:
        import sqlite3

        src = sqlite3.connect(f"file:{old}?mode=ro", uri=True)
        try:
            tmp = new + ".migrating"
            dst = sqlite3.connect(tmp)
            try:
                with dst:
                    src.backup(dst)
            finally:
                dst.close()
            os.replace(tmp, new)
        finally:
            src.close()
        MIGRATED_FILES.append(old)
    except Exception:                                   # noqa: BLE001 - 迁移不许挡住启动
        # backup() 失败（极老的文件格式 / 锁死）就退回整文件复制，至少别让用户空库
        try:
            shutil.copy2(old, new)
            MIGRATED_FILES.append(old)
        except OSError:
            pass


def _migrate_legacy(dest: str) -> None:
    """**不再**从平台目录搬运旧数据（用户 2026-12-05 要求）。

    之前会从 ``%APPDATA%\\LinX`` / ``%LOCALAPPDATA%\\LinX`` 复制
    ``settings.json`` 和 ``linx.db``（含 WAL）到绿色版目录，导致新包明明
    "不迁移"，一打开聊天记录还是冒出几个月前的旧消息。现在只保留同一个
    目录内的旧库改名 ``feiq.db`` → ``linx.db``，平台目录一概不碰。
    """
    if dest in _MIGRATED:
        return
    _MIGRATED.add(dest)
    _migrate_db_name(dest)


def config_dir() -> str:
    """返回配置目录（``settings.json`` 所在处；不存在则创建）。"""
    portable = _portable_home()
    if portable is not None:
        _migrate_legacy(portable)
        return portable
    return _platform_config_dir()


def _portable_data_dir(base: str) -> str:
    """绿色版：把运行期文件统一收进 ``<exe目录>/data``，返回该目录。

    ★ 1.9.98（用户 2026-12-10 要求）：发版目录里只该有
    ``_internal / skins / LinX.exe / settings.json``；数据库、日志、崩溃日志、
    收件目录、unknown_cmd 全是跑起来才有的，全塞根目录会让用户分不清
    "哪些是程序的、哪些是我的数据"。

    首次升级时把根目录里**已存在**的运行期条目搬进来（只 move、不复制，
    失败就保持旧位置 —— 绝不能搬一半）。搬不动 ``linx.db`` 时整体退回根目录，
    否则会在 data/ 里新建一个空库，用户看到的将是"聊天记录全没了"。
    """
    if base in _DATA_DIR_CACHE:
        return _DATA_DIR_CACHE[base]
    target = base
    if _is_writable(base):
        data_dir_path = os.path.join(base, DATA_SUBDIR_NAME)
        try:
            os.makedirs(data_dir_path, exist_ok=True)
        except OSError:
            log.warning("创建数据子目录失败，继续用程序目录：%s", data_dir_path)
            data_dir_path = ""
        if data_dir_path and _is_writable(data_dir_path):
            moved_all = True
            for name in _RUNTIME_ENTRIES:
                src = os.path.join(base, name)
                dst = os.path.join(data_dir_path, name)
                if not os.path.exists(src) or os.path.exists(dst):
                    continue
                try:
                    shutil.move(src, dst)
                    log.info("数据搬家：%s → %s", name, DATA_SUBDIR_NAME)
                except OSError:
                    log.warning("数据搬家失败（保持原位置）：%s", src, exc_info=True)
                    if name == "linx.db":
                        moved_all = False
            if moved_all:
                target = data_dir_path
    _DATA_DIR_CACHE[base] = target
    return target


def data_dir() -> str:
    """返回数据目录（数据库、聊天记录、日志、收件目录等）。

    绿色版下它是 ``<exe目录>/data``；平台目录模式（没写权限时）不变。
    """
    portable = _portable_home()
    if portable is not None:
        _migrate_legacy(portable)
        return _portable_data_dir(portable)
    path = _platform_data_dir()
    _migrate_db_name(path)          # 改名后老库 feiq.db → linx.db
    return path


def _default_font_size() -> int:
    """界面基准字号（pt）的缺省值 —— **按平台分档**（§2.61）。

    * Windows = 9：原版主窗好友树就是宋体 9pt（12px 点阵），逐像素对齐过。
    * 其他平台 = 10：没有点阵宋体，9pt 的矢量轮廓又小又虚；而且 GNOME/KDE
      默认界面字号本来就是 10~11pt。

    与 :data:`linx.ui.theme.BASE_FONT_PT` 保持一致；两边分开写是因为
    store 层不该 import ui 层。
    """
    return 9 if sys.platform == "win32" else 10


@dataclass
class Settings:
    """全部可配置项。

    字段对照飞秋菜单（[RE] 由 142 号菜单资源提取）：
      基本设置 / 外观设置 / 信息查看管理 / 发送选项 / 用户状态
    """

    # ---- 身份 ----
    user_name: str = ""
    """**用户名（昵称）**，可空。

    ★ 1.8.24（§2.113）：空表示"用户没设昵称"，界面与报文一律回落到
    :attr:`login_name`（系统登录名）。以前加载时会把它兜底成系统登录名，
    结果"没设昵称"和"设了昵称"在显示层**无法区分** —— 用户改了昵称，
    配置文件里是新的，界面上却还是登录名，正是这个坑。
    """
    group: str = "我的好友"
    signature: str = ""
    absence: int = 0

    # ---- 网络 ----
    port: int = 2425
    extra_targets: list[str] = field(default_factory=list)
    extra_subnets: list[str] = field(default_factory=list)
    """其他网段好友（"网段好友IP设置"里的 IP 范围列表）。

    ★ 1.10.15：从"随便一个地址串"升级为**范围条目**：``192.168.2.7``（单 IP）
    或 ``192.168.2.1-192.168.2.254``（起-止），解析见 :mod:`linx.net.subnet`。
    """
    subnet_batch_enabled: bool = False
    """刷新时，分批次增加其它网段好友（原版同名复选框）。"""
    subnet_batch_size: int = 255
    """分批时每批发送的 IP 数（原版默认 255）。"""
    subnet_batch_interval: float = 3.0
    """分批时每两批之间的间隔秒数（原版默认 3）。"""
    subnet_ip_list_enabled: bool = False
    """刷新时从下面指定的 IP 列表中获取好友（原版同名复选框）。"""
    subnet_ip_list: list[str] = field(default_factory=list)
    """指定的 IP 列表：``ip`` 或 ``ip:port``。"""
    enable_multicast: bool = False
    bind_ip: str = ""
    """指定用哪块网卡（原版「网络设置 → 指定 IP 地址」）。

    ★ 1.9.63（§2.217）：多网卡机器（Hyper-V/WSL 一堆虚拟网卡）上，"我是谁"
    以前只能靠 :func:`linx.core.engine.ip_rank` 猜。原版允许钉死一个地址，
    钉住之后**只从这块网卡收发**、界面也显示它。空串 = 自动（按 ip_rank 选）。
    **下次运行生效**（套接字在启动时绑定，与原版提示一致）。
    """
    refresh_interval: int = 0
    """定时重新广播上线的间隔（秒）。0 = 关闭（默认，避免打扰同网段其他人）。"""
    offline_timeout: int = 180
    """超过该秒数未收到报文即判定对方离线（飞秋原版无此机制，会残留幽灵好友）。"""
    dedupe_by_host: bool = True
    """同一主机多网卡只显示一条（飞秋原版会重复显示）。"""
    ipmsg_compatible: bool = True
    """兼容飞鸽传书(IPMsg) —— 对应飞秋同名开关"""
    feiq_compat_ver: bool = True
    """出站报文的 Ver 段采用飞秋格式（``1_lbt6_0#128#<MAC>#…#9``）。

    实测原版飞秋本身发的就是这种"能力信标"式 Ver 串。开启后对端更可能
    把本客户端识别为同类；关闭则退回 IPMSG 规范要求的 ``"1"``。
    """
    legacy_encoding: bool = False
    """与老版本通信时使用 GBK 编码"""

    # ---- 基本设置（系统设置页，照原版截图逐项 §2.33）----
    auto_start: bool = False
    start_minimized: bool = False
    double_click_to_tray: bool = False
    always_on_top: bool = False
    """主窗口始终保持在其他窗口前端（2027-01-01 起默认**不勾**，用户要求）"""
    auto_hide_dock: bool = True
    """主窗口停靠边缘时自动隐藏（"主动停靠隐藏"）"""
    save_history: bool = True
    #: —— 下面是原版「系统设置」页的其余勾选项（§2.33 复刻）——
    tray_left_click_show: bool = False
    """左键单击托盘图标打开主界面（原版默认不勾，单击无动作）"""
    run_minimized: bool = True
    """双击运行程序时，程序自动最小化"""
    close_to_tray: bool = False
    """关闭主面板时，不退出程序，最小化到任务栏（False = 点 X 直接退出）"""
    minimize_on_idle: bool = True
    """程序运行过程中，占用内存自动最小化（复写版暂不做内存监测，仅存配置）"""
    auto_check_update: bool = True
    """自动检查最新版本（复写版暂不联网检查，仅存配置）"""
    no_dock_bottom: bool = False
    """主面板不自动停靠在下方"""

    language: str = "zh"
    """界面语言（§2.232）：``zh`` / ``en``。默认中文 —— **中文模式与改造前逐字一致**。"""
    cfg_store: str = "xml"
    """配置设置信息保存位置：registry / xml（复写版恒用 JSON 文件，仅存配置）"""
    hotkey_show_window: str = "Ctrl+Alt+X"
    """提取消息、打开窗口热键（原版默认 Ctrl+Alt+X；空 = 不启用）"""
    hotkey_boss_key: str = ""
    """老板键（隐藏显示所有飞秋窗口）；空 = 不启用"""
    hotkey_recent: str = ""
    """最近联系人热键；空 = 不启用"""
    icon_online: str = ""
    icon_offline: str = ""
    icon_hide: str = ""
    icon_msg: str = ""
    """在线/离线/隐身/消息自定义图标路径（复写版用自绘图标，暂不生效，仅存配置）"""
    show_input_state: bool = True
    notify_peer_online: bool = True
    """【已弃用 · 1.10.16】好友上线不再通知；字段保留只为兼容旧 settings.json。"""
    notify_peer_offline: bool = True
    """【已弃用 · 1.10.17】好友下线不再弹气泡；字段保留只为兼容旧 settings.json。"""
    use_auto_reply: bool = False
    auto_reply_text: str = "我现在不在，稍后回复你。"
    show_peer_version: bool = False
    """在好友列表显示对方版本号"""
    clear_all_on_exit: bool = False
    auto_group: bool = True
    """「我的好友组下成员自动分组」——按对端自己声明的"组名"建子分组。

    关掉之后所有好友平铺在「我的好友」下面（对端组名杂乱时更清爽）。
    对应原版右键菜单里同名勾选项（§2.17 实测）。
    """
    local_groups: dict[str, str] = field(default_factory=dict)
    """本地视图分组：``{ip: 组名}``。

    飞秋的"把好友移动到组 / 修改组名"只改**本地视图**，不动对端声明的组名
    （对端的组名是从它的报文中读来的，我们改不了）。所以单独存一层覆盖表，
    分组时优先用它。空表 = 完全按对端声明的组名。
    """
    """退出并清空所有设置信息"""

    # ---- 发送选项（对应飞秋 327 号菜单）----
    send_with_enter: bool = False
    """True = Enter 直接发送（原版行为）；False = **Enter 只换行**。

    ★ 1.5.12 用户明确要求：`聊天窗录入信息后按回车不要发送消息，必须点击发送键
    或者 alt+s`。所以默认改成 False，并且在 :meth:`load` 里对老配置**强制**
    迁一次（老配置存的是原版默认值 True —— 只改类默认值对老用户无效）。
    """
    close_after_send: bool = False
    notify_on_open: bool = False
    """对方打开信息时通知（需要回执）"""
    close_with_esc: bool = True
    clear_input_after_close: bool = True
    release_resource_after_close: bool = True
    send_later_when_offline: bool = False
    """（已废弃）对方离线时排队、上线后补发。

    现在与飞秋一致：**离线直接判发送失败**，不攒消息。
    字段仅为兼容老配置文件而保留，程序不再读取它。
    """

    # ---- 外观 ----
    skin: str = "steel"
    """皮肤：默认 **钢蓝**（原版格局，2027-01-01 用户要求改回；1.10.18~1.10.22 是
    Apple 浅色）。其它可选：Apple 浅色 / Apple 深色 / 陶土 / Fluent 浅色 / 贵族紫 /
    水晶蓝 / 天际蓝 / 苹果绿 / 沙漠黄 / 玫瑰红 / Windows 经典 / 石墨深色 /
    Material 3 浅紫 / Catppuccin / Nord。
    ★ 原版采样的"飞秋青"已整体移除（版权，§2.34）—— 老配置里的
    ``"linx"``/``"windows"`` 由 :func:`linx.ui.theme.get_palette` 回退到默认。"""
    opacity: float = 1.0
    font_family: str = ""
    font_size: int = field(default_factory=_default_font_size)
    """界面基准字号（pt）。§2.61 逐像素定案：**Windows 必须留在 9** ——
    原版主窗好友树/搜索框就是宋体 9pt(12px 点阵)，10pt 会比原版大一号
    （分组标题墨迹宽度 71 / 73 / 84 px @ 原版 / 9pt / 10pt）。
    其他平台缺省 10（没有点阵宋体，9pt 太小）。
    聊天区的 12pt 由 `theme.MESSAGE_FONT_PT` 单独控制，与这里无关。"""
    icon_size: str = "large"
    """large / small / tree"""
    list_style: str = "tree"
    """tree / list"""
    compact_profile: bool = False
    """显示清爽资料"""
    show_images_in_history: bool = True
    """聊天记录显示图片（关掉可提速省内存）"""

    # ---- 文件 ----
    download_dir: str = ""
    open_folder_after_receive: bool = False
    auto_accept_files: bool = False
    """仅在内网且可信时才建议开启"""
    max_concurrent_transfers: int = 3

    send_speed_limit: int = 0
    """发送文件网速限制（0~10000，**0 = 不限制，值越大速度越小**）。

    照抄原版的语义：原版那个编辑框的提示原文是
    ``发送文件网速限制(0-10000,0不限制,值越大速度越小)`` —— 它**不是**字节速率，
    而是一个"延迟参数"。换算与实现见 :func:`linx.net.transfer.limit_to_delay`。
    """

    # ---- 文件共享（§2.83）----
    share_enabled: bool = False
    """允许局域网好友查看我共享目录里的文件。

    ★ 与刚去掉的「查看用户 Windows 共享文件」无关：那个是打开对端的 SMB
    共享，这个是本复写版自己的一条私有通道（``0x7E/0x7F/0x7C``）。
    """
    share_dir: str = ""
    """**老字段**（1.6.5 及以前）：当时只能共享一个目录。

    ★ 现在改用 :attr:`share_items`。这个字段留着是为了**读老配置**：
    ``share_items`` 为空时它照样算一条共享，用户不用重新设置。
    """
    share_items: list[str] = field(default_factory=list)
    """共享出去的条目（**文件或文件夹**的绝对路径，可以多个，§2.84）。

    ★ 原版就是这么存的：实测样本里 ``software`` 目录和 ``a.txt`` 文件出现在
    根清单的**同一层**（用 ``||`` 隔开），说明它是"共享列表"而不是"共享目录"。
    用户 2026-10-27 第二次纠正："现在只能共享文件夹，无法共享单个文件，
    并且也无法共享多个文件夹和文件。"
    """

    share_password: str = ""
    """共享密码（空 = 谁都能看，§2.84）。

    ★ 两个通道共用这一个密码：本版的 ``0x7F`` 应答直接给清单（不校验），
    原版那套 ``0x90`` 才会回 ``Error:Input Password!`` 并等 ``0x92``。
    原版设置页里这个框叫「共享密码」，紧跟着还有「密码提示问题」和
    「密码有限期」（原文就是"有限期"，不是"有效期"）。
    """

    share_password_tip: str = ""
    """密码提示问题（原版文案），设了密码时回给对端当提示。"""

    # ---- 群聊（§2.82）----
    chat_groups: list[dict] = field(default_factory=list)
    """本地群组：``[{"id": "3f7a1c02", "name": "研发组", "members": [ip, ...]}]``。

    ★ 别和 ``group``（我自己的分组名）/ ``local_groups``（好友分组覆盖表）
    混了 —— 那两项是"我的好友"树里的分组，这个是群聊。
    """

    # ---- 勿扰 ----
    do_not_disturb: bool = False
    """勿扰模式（原版菜单项 ``设置成勿扰不弹消息框模式``）。

    开启后收到消息**不自动弹出聊天窗**、托盘不动画，只在列表里把该好友标成
    有新消息 —— 需要用户自己点开看。"""

    # ---- 截图（原版字符串表 18696/18698/18700：个性设置里的三项）----
    screenshot_hotkey: str = ""
    """截图热键（如 ``Ctrl+Alt+A``）；空 = 不启用。

    教程（官网截图页）方式二："启用截图快捷键，用快捷键开始截图 ——
    设置好截图热键后，以后只要按设置的热键即可开始截图"。
    注册的是**全局热键**（飞秋最小化到托盘时也能按）。"""
    screenshot_hide_window: bool = False
    """截图时隐藏当前窗口（原版："截图时隐藏当前窗口"）。

    开启后按截图时先把主窗/聊天窗藏起来再进遮罩，避免把自己的界面截进去。"""
    screenshot_hide_delay_ms: int = 220
    """隐藏当前窗口后的等待时间（毫秒，原版："截图时隐藏当前窗口等待时间"，
    教程注："会有一个等待当前窗口隐藏的时间，这个时间是可以自定义的"）。"""

    # ---- 断点续传 ----
    resume_threshold_kb: int = 1024
    """超过该大小（KB）的文件才启用断点续传。

    官网（文件断点续传页）:「**默认文件大于 1M 时才开启**，也可自定义设置」。
    所以默认值就是 **1024**。设成 ``0`` 表示**不限文件大小，一律可续传**
    —— 小文件本来一瞬间就传完，为它们维护 ``.part`` 得不偿失。
    """

    # ---- 通知 ----
    sound_enabled: bool = True
    knock_enabled: bool = True

    # ---- 内部 ----
    version: int = 6
    """配置结构版本。2 = §2.61 字号体系（**基准字号仍是 9pt**，只把聊天区
    独立提到 12pt；这是一次"语义变更"标记，不再迁移 ``font_size`` 的值）。
    3 = 1.5.12 起「Enter 只换行」（把老配置里的 ``send_with_enter=True`` 强制改掉）。
    4 = 1.8.23 §2.111：默认皮肤从 ``fluent`` 换成 ``steel``（原版格局）。
    5 = 1.10.18 重新设计 UI：默认皮肤从 ``steel`` 换成 ``apple_light``（Apple 设计语言）。
    6 = 2027-01-01 用户要求：默认皮肤改回 ``steel``；``always_on_top`` 默认改不勾。

    ⚠️ 4/5/6 的迁移**只改"还是老默认值"的配置**：磁盘上 ``skin == "fluent"`` 才换成
    ``steel``，``skin == "steel"`` 才换成 ``apple_light``，``skin == "apple_light"``
    才换回 ``steel``。用户自己挑过的其它皮肤不动；迁移只跑一次（``version`` 落到
    当前值），之后用户再挑回老皮肤也不会被改。"""

    # ------------------------------------------------------------------
    # 派生身份（只读，不参与序列化）
    # ------------------------------------------------------------------
    @property
    def login_name(self) -> str:
        """系统登录名（Windows 账号 / ``$USER``）。

        **只读**：它是环境事实，不是设置项，所以不进 ``asdict()``、不写进
        ``settings.json``，也不会被"导入设置"覆盖（§2.113）。
        """
        return _default_user_name()

    @property
    def display_name(self) -> str:
        """对外的**显示名 / 报文里的 SenderName**：``用户名 → 登录名``。

        判据与 :attr:`linx.model.peer.Peer.display_name` 完全一致（§2.106）：
        设了用户名就用用户名，**没设**就用登录名 —— 原版就是这个行为，
        用户在设置页把名字留空，界面上看到的是系统账号名而不是空白。

        ★ 1.8.24（§2.113）：所有"我自己叫什么"的地方都必须走这个属性，
        不许再各自取 ``settings.user_name`` —— 那样"留空"就会显示成空串。
        """
        return (self.user_name or "").strip() or self.login_name

    @classmethod
    def _clean_fields(cls, raw: dict[str, Any]) -> dict[str, Any]:
        """只留已知字段，且值类型要与默认值一致（坏字段沿用默认值）。"""
        out: dict[str, Any] = {}
        for f in fields(cls):
            if f.name not in raw:
                continue
            value = raw[f.name]
            if f.default is not MISSING:
                sample = f.default
            elif f.default_factory is not MISSING:
                sample = f.default_factory()
            else:
                sample = None
            if isinstance(sample, bool):
                ok = isinstance(value, bool)
            elif isinstance(sample, int):
                ok = isinstance(value, int) and not isinstance(value, bool)
            elif isinstance(sample, float):
                ok = isinstance(value, (int, float)) and not isinstance(value, bool)
            elif isinstance(sample, str):
                ok = isinstance(value, str)
            elif isinstance(sample, dict):
                ok = isinstance(value, dict)
            elif isinstance(sample, list):
                ok = isinstance(value, list)
            else:
                ok = True
            if ok:
                out[f.name] = value
        return out

    @classmethod
    def load(cls, path: Optional[str] = None) -> "Settings":
        """从磁盘读取配置；文件缺失或损坏时返回默认值。"""
        path = path or os.path.join(config_dir(), "settings.json")
        if not os.path.exists(path):
            inst = cls()
            # ★ 1.8.24（§2.113）：**不再把系统登录名塞进 user_name**。
            #   以前这里写 `inst.user_name = inst.user_name or _default_user_name()`，
            #   结果磁盘上永远存着一份"假昵称"，用户之后设的昵称到底有没有
            #   生效、界面为什么还显示登录名，全都没法查。现在 user_name 保持
            #   空 = "没设昵称"，显示时由 `display_name` 回落到登录名。
            inst.download_dir = inst.download_dir or _default_download_dir()
            _ensure_download_dir(inst)
            return inst
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError):
            # 配置损坏不应导致程序无法启动
            inst = cls()
            inst.download_dir = _default_download_dir()
            _ensure_download_dir(inst)
            return inst
        if not isinstance(raw, dict):
            raw = {}

        clean = cls._clean_fields(raw)
        # ★ 判"老配置"要看**磁盘上有没有 version 这个键**，不能看 `inst.version`：
        #   `cls(**clean)` 对缺失的键会用类默认值（2），那样 `inst.version < 2`
        #   恒为假，迁移永远不会触发 —— 1.4.9 存下来的配置里根本没这个键。
        try:
            stored_version = int(raw.get("version") or 0)
        except (TypeError, ValueError):
            stored_version = 0
        inst = cls(**clean)
        # §2.61：**Windows 上不做 font_size 的 9→10 迁移**。第一版曾把默认字号
        # 提到 10pt，实测比原版大一号（好友树分组标题墨迹 84px vs 原版 71px），
        # 已回退到 9；老配置里存的 9 就是正确值，不能再改。
        # 其他平台反过来：1.4.9 的 Linux 包把默认值存成了 9，而那边 9pt 太小，
        # 所以要迁一次到 10。
        if stored_version < 2:
            if sys.platform != "win32" and inst.font_size == 9:
                inst.font_size = 10
            inst.version = 2
        # ★ 1.5.12：用户要求"回车不许发送"。老配置里存的是原版默认的 True，
        #   只改类默认值对老用户**无效**（cls(**clean) 会把 True 读回来），
        #   所以这里按版本号强制迁一次。用户之后自己再打开开关就不再覆盖。
        if stored_version < 3:
            inst.send_with_enter = False
            inst.version = 3
        # ★ 1.8.23（§2.111）：默认皮肤 fluent → steel（"原版格局"）。
        #   理由同上：只改类默认值对老用户无效（``cls(**clean)`` 会把磁盘上的
        #   ``"fluent"`` 读回来），必须按版本号迁一次。判据是"**还是老默认值**"
        #   —— 老版本里 fluent 就是默认值，用户没主动挑过皮肤时存的必然是它。
        #   迁移只跑一次（version 落到 4），之后用户自己挑回 fluent 不会被再改。
        if stored_version < 4:
            if inst.skin == "fluent":
                inst.skin = "steel"
            inst.version = 4
        # ★ 1.10.18：默认皮肤 steel → apple_light（Apple 设计语言，重新设计 UI）。
        #   只迁"还是老默认值 steel"的配置；用户主动挑过的其它皮肤不动。
        if stored_version < 5:
            if inst.skin == "steel":
                inst.skin = "apple_light"
            inst.version = 5
        # ★ 2027-01-01 用户要求：默认皮肤 apple_light → steel（改回原版格局）；
        #   always_on_top 默认改为不勾（老配置里存的是旧默认 True，同 send_with_enter
        #   的先例，按版本号强制改一次，之后用户自己打开就不再覆盖）。
        if stored_version < 6:
            if inst.skin == "apple_light":
                inst.skin = "steel"
            inst.always_on_top = False
            inst.version = 6
        # ★ 1.8.24（§2.113）：这里原来有一句
        #   `if not inst.user_name: inst.user_name = _default_user_name()`，
        #   是"自己看自己显示成登录名"的**直接元凶**：它把系统登录名写进了
        #   user_name 字段并落盘，于是 user_name 永远非空，`display_name`
        #   的回落分支成了死代码，而改昵称的路径又只写配置不刷界面。
        #   现在删掉：user_name 空就是"没设昵称"，由 display_name 回落。
        # ★ 1.8.14：**重装系统后，配置里存的下载目录会变成死路径**。
        #   本机实测（2026-11-08，用户重装 Windows 后换了用户名）：配置里还是
        #   ``C:/Users/<旧用户名>/Desktop``，那个目录连同整个旧用户配置一起没了，
        #   而它的**父目录还在** ⇒ ``os.makedirs()`` 抛 ``[WinError 5] 拒绝访问``。
        #   症状：收图/收文件全部失败，界面上只有一句"保存内嵌图片失败：拒绝访问"，
        #   用户根本想不到是"下载目录"这个设置项的问题。
        #   ★ 1.9.6（§2.146）补：另有一种更隐蔽的形态 —— **目标目录本身还在**。
        #   本机实测：``C:/Users/<旧用户名>/Desktop`` 目录存在、``isdir`` 为真，
        #   但 ACL 不给我们写，于是以前那句"是目录就直接放行"把死路径当活路径，
        #   收图时 ``open('wb')`` 才炸。现在改成真实写入探测，两种形态都能兜住。
        #   这里做一次兜底：目录不可用就临时改用默认目录，并把原值记在
        #   ``_download_dir_reset_from`` 上（**不是 dataclass 字段，不会被写回配置**，
        #   免得"网络盘暂时没挂上"这种临时情况把用户的设置永久改掉）。
        _ensure_download_dir(inst)
        return inst

    def save(self, path: Optional[str] = None) -> None:
        """原子写入，避免断电/崩溃产生半截配置。"""
        path = path or os.path.join(config_dir(), "settings.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        payload = json.dumps(asdict(self), ensure_ascii=False, indent=2)
        dirname = os.path.dirname(path) or "."
        fd, tmp = tempfile.mkstemp(dir=dirname, prefix=".settings-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp, path)
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


#: ``Settings`` 的**可写字段名**集合。
#:
#: ★ 为什么不用 ``hasattr(settings, key)``：``login_name`` / ``display_name``
#:   是只读 property，``hasattr`` 对它们返回 True，接着 ``setattr`` 会抛
#:   ``AttributeError: property ... has no setter`` —— 而 ``update()`` 是在
#:   GUI 线程里被各种路径调用的，这个异常一旦漏出就是"点了确定没反应"。
_FIELD_NAMES = frozenset(f.name for f in fields(Settings))


class SettingsManager:
    """线程安全的配置管理器（带防抖自动保存）。"""

    def __init__(self, path: Optional[str] = None, autosave_delay: float = 0.5) -> None:
        self.path = path or os.path.join(config_dir(), "settings.json")
        self.settings = Settings.load(self.path)
        self._lock = threading.RLock()
        self._timer: Optional[threading.Timer] = None
        self._autosave_delay = autosave_delay

    def update(self, **kwargs: Any) -> None:
        """批量更新配置并安排一次延迟保存。

        只认**真实字段**（:data:`_FIELD_NAMES`）：派生属性是只读的，
        写它们会抛 ``AttributeError``（见上面的说明）。
        """
        with self._lock:
            for key, value in kwargs.items():
                if key in _FIELD_NAMES:
                    setattr(self.settings, key, value)
            self._schedule()

    def _schedule(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        self._timer = threading.Timer(self._autosave_delay, self.flush)
        self._timer.daemon = True
        self._timer.start()

    def flush(self) -> None:
        with self._lock:
            try:
                self.settings.save(self.path)
            except OSError as exc:
                log.warning("保存设置失败：%s", exc)

    def export_json(self, target: str) -> None:
        """导出设置（对应飞秋"导出设置及数据"）。"""
        with open(target, "w", encoding="utf-8") as fh:
            json.dump(self.settings.to_dict(), fh, ensure_ascii=False, indent=2)

    def import_json(self, source: str) -> None:
        """导入设置；文件读不了或不是 JSON 对象时抛 ``ValueError`` 给界面提示。"""
        try:
            with open(source, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError) as exc:
            raise ValueError(f"无法读取设置文件：{exc}") from exc
        if not isinstance(raw, dict):
            raise ValueError("不是有效的设置文件")
        with self._lock:
            for k, v in Settings._clean_fields(raw).items():
                setattr(self.settings, k, v)
            self.flush()


def _default_user_name() -> str:
    """默认用户名：优先系统登录名，失败则用主机名。"""
    for key in ("USERNAME", "USER", "LOGNAME"):
        v = os.environ.get(key)
        if v:
            return v
    try:
        import socket

        return socket.gethostname() or "LinX 用户"
    except Exception:
        return "LinX 用户"


#: 接收目录的**子目录名**。程序名早就改成「邻讯」了，目录名不许再带原产品字样。
#: ★ 1.9.98：改成英文 —— 中文目录名在压缩包、命令行、跨系统拷贝时反复出问题
#:   （乱码 / 编码不一致 / 脚本引用困难），用户 2026-12-10 点名要求英文名。
RECV_DIR_NAME = "Received Files"

#: 改英文之前的旧目录名。老用户目录里可能已经有文件，必须**原地改名**而不是
#: 另建一个空目录把旧文件落在那里。
_OLD_RECV_DIR_NAME = "接收文件"


def _default_download_dir() -> str:
    """默认接收目录：**数据目录下的 ``接收文件``**（§2.147）。

    数据目录就是 ``settings.json`` / ``linx.db`` / 日志所在的那一个 —— 绿色版
    打包后 = **可执行文件所在目录**，所以收到的文件跟程序数据放在一起，
    整个文件夹拷走就搬完了。

    以前是 ``~/Downloads/飞秋接收文件``，两个毛病：① 绿色版的数据都在 exe 边上，
    唯独收到的文件跑到用户「下载」文件夹，备份/换机器时会漏；② 目录名还带着
    原产品的名字，而本产品叫「邻讯」。
    """
    return os.path.join(data_dir(), RECV_DIR_NAME)


def _fallback_download_dir() -> str:
    """数据目录不可写（装在 Program Files、只读介质）时的兜底接收目录。"""
    return os.path.join(os.path.expanduser("~"), "Downloads", RECV_DIR_NAME)


def _rename_recv_dir(path: str) -> str:
    """把沿用旧中文名的收件目录**原地改名**成英文名，返回最终路径。

    只处理"最后一段正好叫 ``接收文件``"的路径（默认目录、或用户自己挑的
    同名列）；网络路径不动 —— 对没挂上的 SMB 执行 rename 会卡住启动。
    改名失败（占用/权限）就保持原路径，绝不让文件落到一个新建的空目录里。
    """
    raw = (path or "").strip().rstrip("\\/")
    if not raw or raw.startswith(("\\\\", "//")):
        return path
    if os.path.basename(raw) != _OLD_RECV_DIR_NAME:
        return path
    parent = os.path.dirname(raw)
    new_path = os.path.join(parent, RECV_DIR_NAME)
    if os.path.exists(new_path):
        return new_path                      # 已经迁过（或用户自己建过）
    if not os.path.isdir(raw):
        return new_path                      # 目录还没建，直接给新名字
    try:
        os.rename(raw, new_path)
        return new_path
    except OSError:
        log.warning("收件目录改名失败（保持原名）：%s", raw)
        return path


def _pick_default_download_dir() -> str:
    """挑一个**真的能写**的默认接收目录。

    首选数据目录（绿色版 = exe 边上）；写不进去才退到 ``~/Downloads/接收文件``。
    两个都不行就返回首选路径 —— 留个可读的路径，真正写的时候再报原始错误，
    **不阻断启动**。
    """
    primary = _default_download_dir()
    if _is_writable(primary):
        return primary
    secondary = _fallback_download_dir()
    if _is_writable(secondary):
        return secondary
    return primary


def _legacy_download_dirs() -> tuple[str, ...]:
    """改名前的默认接收目录（老配置里存的就是它）。"""
    return (os.path.join(os.path.expanduser("~"), "Downloads", "飞秋接收文件"),)


def _norm_path(path: str) -> str:
    """比较路径用：展开 ``~``、去掉尾部分隔符、统一大小写（Windows）。"""
    return os.path.normcase(os.path.normpath(os.path.expanduser(path.strip())))


def _is_legacy_download_dir(path: str) -> bool:
    """这个路径是不是**旧默认值**（不是用户自己挑的目录）。"""
    return _norm_path(path) in {_norm_path(p) for p in _legacy_download_dirs()}


#: ``下载目录 → 实际可写图片目录`` 的判定缓存（同一配置只碰一次磁盘）
_IMAGE_DIR_CACHE: dict[str, str] = {}


def image_write_dir(download_dir: str) -> str:
    """返回**真正能写**的图片目录，写不进去就退到临时目录（§2.146）。

    正常返回 ``<下载目录>/images``；判定不合格时返回
    ``<系统临时目录>/linx-images``。

    为什么不能简单拼字符串：``download_dir`` 可能是重装系统前那个用户的桌面 ——
    目录还在、``os.path.isdir`` 为真，但 ACL 不让写。收图/截图于是全死在
    ``open(path, "wb")`` 上：**图片收全了却看不见**，日志里只有一句
    "拒绝访问"，用户根本不会想到是下载目录。这里用真实写入探测
    （:func:`_is_writable`，自带缓存）判一次，不合格就退到临时目录，
    宁可图存到临时位置也**必须让它显示出来**。

    网络路径（``\\\\``、``//``）不探测也不兜底，原样返回 —— 同
    :func:`_ensure_download_dir`：打到没挂上的 SMB 上会卡十几秒。
    """
    base = (download_dir or "").strip()
    hit = _IMAGE_DIR_CACHE.get(base)
    if hit:
        return hit
    if not base:
        preferred = ""
    else:
        preferred = os.path.join(base, "images")
        if preferred.startswith(("\\\\", "//")):
            return preferred
    if preferred and _is_writable(preferred):
        _IMAGE_DIR_CACHE[base] = preferred
        return preferred
    fallback = os.path.join(tempfile.gettempdir(), "linx-images")
    try:
        os.makedirs(fallback, exist_ok=True)
    except OSError:
        # 临时目录都建不出来：返回路径，让调用方在真正写时拿到原始错误
        pass
    _IMAGE_DIR_CACHE[base] = fallback
    return fallback


def _is_foreign_default_recv_dir(path: str) -> bool:
    """判断这个收件目录是不是"**另一个安装目录**自动生成的默认值"。

    绿色版默认收件目录跟着程序走（``<exe>/data/Received Files``，1.9.98 之前
    是 ``<exe>/接收文件``）。用户把整个文件夹拷到别处后，``settings.json`` 里
    记的仍是**旧位置**的绝对路径 —— 于是"接收目录没跟着程序走"（用户
    2026-12-10 报障）。

    :return: True 表示可以安全地重新指到当前程序的默认目录。
    """
    raw = (path or "").strip().rstrip("\\/")
    if not raw:
        return False
    base = os.path.basename(raw)
    if base not in (RECV_DIR_NAME, _OLD_RECV_DIR_NAME):
        return False
    parent = os.path.dirname(raw)
    owners = [parent]
    if os.path.basename(parent) == DATA_SUBDIR_NAME:
        owners.append(os.path.dirname(parent))
    for owner in owners:
        if (
            os.path.exists(os.path.join(owner, "LinX.exe"))
            or os.path.exists(os.path.join(owner, "LinX"))
            or os.path.isdir(os.path.join(owner, "_internal"))
        ):
            return True
    return False


def _ensure_download_dir(inst: "Settings") -> None:
    """确定本次运行到底往哪儿收文件（见 :meth:`Settings.load` 里的说明）。

    判定顺序：

    1. 空值 → 默认目录（数据目录下的 ``接收文件``）；
    2. **旧默认值**（``~/Downloads/飞秋接收文件``）→ 迁到新默认目录（§2.147）；
    3. 网络路径（``\\\\``、``//``）→ 原样保留，不探测也不改写；
    4. **真能写进去**（建目录 + mkstemp 探测）→ 继续用；
    5. 写不进去（权限/盘符不存在/父目录不可写/旧用户名残留目录）→ 换默认目录。

    原值放在 ``_download_dir_reset_from``（不可用）或 ``_download_dir_moved_from``
    （只是按新规则挪了位置）上：**只用于提示，不写回配置**。``asdict()`` 只取
    dataclass 字段，所以这两个属性既不会被序列化，也不会污染用户设置 ——
    网络盘下次挂上来照样能用原来的路径。
    """
    target = (inst.download_dir or "").strip()
    if target:
        # ★ 1.9.98：旧的中文收件目录名原地改成英文（文件不搬、路径不丢）
        moved = _rename_recv_dir(target)
        if moved != target:
            target = inst.download_dir = moved
    if target and _is_foreign_default_recv_dir(target):
        # ★ 1.9.99：旧安装目录留下的默认值 → 重新跟随当前程序所在目录。
        #   只认"目录名是 Received Files / 接收文件 且旁边就是程序本体"的情况，
        #   用户自己挑的目录（哪怕同名）原样保留。
        inst._download_dir_moved_from = target
        inst.download_dir = _pick_default_download_dir()
        return
    if target and _is_legacy_download_dir(target):
        # ★ 1.9.7（§2.147）**按值迁移**：老配置里存的是旧默认目录，用户从来没挑过它。
        #   不迁的话，"绿色版把收到的文件放在程序目录"这条规则对老用户永远不生效。
        #   用值判而不是版本号判：用户自己**手动指定**过旧路径的也会被迁 —— 那正是
        #   本意（跟 `_download_dir_reset_from` 一样只改运行时值，不写回配置，
        #   下次想改回去仍然可以）。
        inst._download_dir_moved_from = target
        inst.download_dir = _pick_default_download_dir()
        return
    if not target:
        inst.download_dir = _pick_default_download_dir()
        return
    # ★ **网络路径一律不碰**。``os.path.isdir`` / ``makedirs`` 打到没挂上的
    #   SMB 共享上会卡十几秒（启动期同步调用 ⇒ 界面直接白等），而"网络盘这次
    #   没连上"本来就该由用户自己决定，不该被我们悄悄改掉。代价是这类路径
    #   出错时仍然只有一句"拒绝访问"，但比启动卡住强。
    if target.startswith(("\\\\", "//")):
        return
    # ★★ **"目录存在"不等于"能写"**（§2.146 用户报障：群发图片收得到、不显示）。
    #   重装系统后 ``download_dir`` 常指向上一个用户的桌面
    #   （``C:/Users/<旧用户名>/Desktop``）：那个目录还在，``isdir`` 为真、
    #   ``os.access(W_OK)`` 也为真（Windows 上它只看只读属性，不看 ACL），
    #   但真往里写就是 ``WinError 5 拒绝访问``。以前这里"存在就放行"，
    #   于是不可用目录被当成可用目录放过去，一路拖到收图时
    #   ``open(path, 'wb')`` 才炸 —— 图片收全了却落不了盘，界面上什么都不出。
    #   改为**真写一次**（``_is_writable`` 会建目录 + mkstemp 探测，带缓存）。
    if _is_writable(target):
        return
    inst._download_dir_reset_from = target
    inst.download_dir = _pick_default_download_dir()

