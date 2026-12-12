"""LinX 入口。

用法::

    python main.py                # 启动图形界面
    python main.py --headless     # 只跑协议引擎（用于服务器/排障）
    python main.py --port 2425    # 覆盖监听端口
    python main.py --no-tray      # 不创建托盘图标
    python main.py --version
    python main.py msg:mail.xml   # 命令行发消息 / 文件 / 图片（原版 feiq.exe msg:*.xml）
    python main.py userxml:f.xml  # 命令行导出好友列表（原版 feiq.exe userxml:*.xml）

设计说明：命令行解析、日志、异常兜底都在这里，业务逻辑一律在 ``linx.*`` 里。
程序中未捕获的异常会写入 ``linx-crash.log``（放在数据目录）——
GUI 程序在 Windows 上以无控制台方式打包后，stderr 是黑洞，
不留一份崩溃日志几乎无法排障。
"""

from __future__ import annotations

import argparse
import faulthandler
import logging
import os
import signal
import socket
import sys
import threading
import time
import traceback
from typing import NoReturn


def _bootstrap_path() -> None:
    """让 ``python /path/to/main.py`` 与 ``python -m linx`` 都能正常导入。"""
    root = os.path.dirname(os.path.abspath(__file__))
    if root not in sys.path:
        sys.path.insert(0, root)


_bootstrap_path()

from linx import APP_DISPLAY_NAME, __version__  # noqa: E402
from linx.store.config import MIGRATED_FILES, app_dir, data_dir  # noqa: E402


# --------------------------------------------------------------------------
# 日志
# --------------------------------------------------------------------------


def setup_logging(verbose: bool, quiet: bool = False) -> str:
    """配置日志，返回日志文件路径。"""
    log_dir = data_dir()
    log_path = os.path.join(log_dir, "linx.log")

    level = logging.DEBUG if verbose else (logging.WARNING if quiet else logging.INFO)
    handlers: list[logging.Handler] = []

    try:
        handlers.append(logging.FileHandler(log_path, encoding="utf-8"))
    except OSError:
        pass
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))

    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s [%(process)d] %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )

    # 工作目录落在哪儿必须留痕：绿色版（exe 旁边）和回落（用户目录）看起来
    # 都"能用"，但用户找不到自己的聊天记录时，只靠猜是猜不出来的（§2.77）。
    logger = logging.getLogger("linx.store")
    norm = lambda p: os.path.normcase(os.path.abspath(p))  # noqa: E731
    base = norm(app_dir())
    # ★ 1.9.98：运行期文件搬进 <exe>/data 之后，这里要能说出"是哪一个"，
    #   否则日志只写"系统用户目录"，用户找不到自己的聊天记录。
    if norm(log_dir) == base:
        where = "可执行文件所在目录"
    elif norm(os.path.dirname(norm(log_dir))) == base:
        where = "可执行文件旁的 data 目录"
    else:
        where = "系统用户目录"
    logger.info("工作目录：%s（%s）", log_dir, where)
    for src in MIGRATED_FILES:
        logger.info("已从老位置复制到工作目录：%s", src)
    MIGRATED_FILES.clear()
    return log_path


_CRASH_HEADER = (
    "# 本文件记录未捕获异常与硬崩溃（faulthandler）。\n"
    "# 只有下面出现「===== 时间 =====」段落才说明程序崩过；\n"
    "# 只有本说明、或完全没有本文件，都表示一切正常。\n"
)


def install_crash_handlers(log_path: str) -> None:
    """把未捕获异常与硬崩溃都留痕。

    ⚠️ 崩溃文件必须**在启动时就打开并常驻**，不能等到出错再建 ——
    ``faulthandler.enable(f)`` 要的是一个已经打开的流，它的用途正是抓
    ``qFatal``/段错误这类**来不及执行任何 Python 代码**的硬崩溃。
    等出事再 open 就什么都抓不到了。

    代价是每次启动都会创建这个文件。为了不让人看到空文件就以为崩过，
    首次创建时写一段说明（见 :data:`_CRASH_HEADER`）。
    """
    crash_path = os.path.join(data_dir(), "linx-crash.log")
    need_header = True
    try:
        need_header = os.path.getsize(crash_path) == 0
    except OSError:
        need_header = True  # 不存在（或读不到）→ 当作新建

    try:
        crash_file = open(crash_path, "a", encoding="utf-8")  # noqa: SIM115 - 需常驻
    except OSError:
        crash_file = None

    if crash_file is not None:
        if need_header:
            crash_file.write(_CRASH_HEADER)
            crash_file.flush()
        faulthandler.enable(crash_file)

    def _excepthook(exc_type, exc_value, exc_tb) -> None:
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        logging.getLogger("linx").error("未捕获异常:\n%s", text)
        if crash_file is not None:
            crash_file.write(f"\n===== {_now()} =====\n{text}\n")
            crash_file.flush()
        # 已经是致命错误，尽力提示用户日志位置后退出
        if "--quiet" not in sys.argv:
            sys.stderr.write(f"\n程序遇到错误，详情见：\n  {crash_path}\n  {log_path}\n")
        # ★ 1.9.95：被「重启应用」拉起的新实例一旦启动失败，必须立刻硬退。
        #   否则 Qt 收尾/错误框会让它挂在那儿，旧实例要干等 20 秒握手 ——
        #   用户看到的现象就是"重启后一直没反应"。
        if "--restart-token" in sys.argv:
            os._exit(1)

    sys.excepthook = _excepthook

    # ★★ 1.10.8（用户 2026-12-11：Linux「重启后又消失，帮我查是谁在杀」）：
    #   只"忽略"信号只能止血，查不出凶手 —— Python 的 signal 处理器拿不到
    #   发送方 pid。改用 **block + sigwaitinfo**：内核返回 ``si_pid``，就是它。
    #
    #   做法仅针对「重启子进程」（argv 带 --restart-token）：
    #     1. 屏蔽 SIGTERM/SIGHUP（新线程继承同一掩码，Qt 线程也收不到）；
    #     2. 起一个守护线程 sigwaitinfo 循环，收到就把 **发送方 pid / 进程名 /
    #        完整命令行** 写进日志，然后继续等（永不退出）。
    #   正常启动的实例不受影响：SIGTERM 仍是"收尾即退"。
    _restart_child = "--restart-token" in sys.argv
    if _restart_child:
        _blocked = {signal.SIGTERM}
        if hasattr(signal, "SIGHUP"):
            _blocked.add(signal.SIGHUP)
        try:
            signal.pthread_sigmask(signal.SIG_BLOCK, _blocked)

            def _sig_watch() -> None:
                import threading

                log = logging.getLogger("linx")
                count = 0
                while True:
                    try:
                        info = signal.sigwaitinfo(_blocked)
                    except InterruptedError:
                        continue
                    except Exception:                        # noqa: BLE001
                        return
                    count += 1
                    pid = int(getattr(info, "si_pid", 0) or 0)
                    comm, cmd = "?", ""
                    try:
                        with open(f"/proc/{pid}/comm", encoding="utf-8", errors="replace") as fh:
                            comm = fh.read().strip()
                        with open(f"/proc/{pid}/cmdline", "rb") as fh:
                            cmd = fh.read().replace(b"\x00", b" ").decode("utf-8", "replace").strip()
                    except OSError:
                        pass
                    log.warning(
                        "重启子进程被外部信号终止请求：信号=%s 发送方 pid=%s[%s] cmd=%s（第 %d 次，已忽略）",
                        info.si_signo, pid, comm, cmd or "-", count,
                    )

            threading.Thread(target=_sig_watch, name="linx-signal-watch", daemon=True).start()
            logging.getLogger("linx").info(
                "重启子进程已屏蔽 SIGTERM/SIGHUP，并启动发送方监视线程"
            )
        except (ValueError, OSError, AttributeError):
            logging.getLogger("linx").exception("重启子进程信号屏蔽失败，退回忽略模式")

    def _on_term(signum, _frame) -> None:
        logging.getLogger("linx").info("收到信号 %s，正在退出", signum)
        raise SystemExit(0)

    for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", signal.SIGTERM)):
        try:
            signal.signal(sig, _on_term)
        except (ValueError, OSError):
            # Windows 上部分信号不可用，忽略
            pass


def _now() -> str:
    import time

    return time.strftime("%Y-%m-%d %H:%M:%S")


# --------------------------------------------------------------------------
# 命令行
# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="linx",
        # ★ 1.9.37（§2.185）：用户可见文案不许出现「飞秋」（`--help` 也看得见）
        description=f"{APP_DISPLAY_NAME} — IPMSG 协议的跨平台局域网即时通讯工具",
        epilog="命令行接口示例：linx msg:mail.xml / linx userxml:friends.xml",
    )
    parser.add_argument("--version", action="version", version=f"{APP_DISPLAY_NAME} {__version__}")
    parser.add_argument("--headless", action="store_true",
                        help="不启动界面，只运行协议引擎（适合在服务器上收文件）")
    parser.add_argument("--port", type=int, default=None, help="覆盖监听端口（默认取配置）")
    parser.add_argument("--wait-port", type=float, default=0.0,
                        help="启动前等待端口释放的最长秒数（重启时由程序自己传入）")
    # ★ 1.9.94（§2.258）：重启握手令牌。新实例把窗口建好之后写一个标记文件，
    #   旧实例看到标记才退出 —— 否则"新进程起来又立刻死"会让用户面对空桌面。
    parser.add_argument("--restart-token", default="", help=argparse.SUPPRESS)
    parser.add_argument("--name", default=None, help="覆盖用户名")
    parser.add_argument("--no-tray", action="store_true", help="不创建系统托盘图标")
    parser.add_argument("--minimized", action="store_true", help="启动后直接最小化")
    parser.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    parser.add_argument("--quiet", action="store_true", help="只输出警告与错误")
    # 仅命令行接口用：等邻居上线 / 等文件传开的时间上限（秒）
    parser.add_argument("--timeout", type=float, default=None,
                        help="命令行接口：等待收件人上线的最长秒数（默认 10）")
    parser.add_argument("--linger", type=float, default=None,
                        help="命令行接口：发完后等待的秒数，给文件传输留时间（默认 6）")
    return parser


def _port_probe(port: int) -> tuple[bool, str, OSError | None]:
    """探测 UDP / TCP 端口是否都能重新占用。

    UDP 用真实 ``bind()``（与 ``UdpTransport`` 的 Windows 行为一致，不开
    ``SO_REUSEADDR``）；TCP 用 ``connect()`` 看有没有活着的监听器，而不是
    再 ``bind()`` —— 否则 TIME_WAIT 会造成误判，反而白等 20 秒。
    """
    if port <= 0:
        return True, "端口 0（无需等待）", None

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind(("", port))
    except OSError as exc:
        return False, f"UDP 绑定端口 {port} 失败：{exc}", exc
    finally:
        sock.close()

    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return False, f"TCP 端口 {port} 仍有监听", None
    except OSError as exc:
        # 连接被拒 / 超时都说明没有活监听；其他 OSError 也按"可启动"处理，
        # 真正的绑定结果稍后由 LinxEngine.start() 给出权威判定。
        return True, "", exc


def restart_marker_path(token: str) -> str:
    """重启握手标记文件的位置（新旧实例必须算出同一个路径）。"""
    return os.path.join(data_dir(), f".restart-{token}.ok")


def write_restart_marker(token: str) -> None:
    """窗口建好后落标记：``<数据目录>/.restart-<token>.ok``。

    内容带 pid 与时间戳，方便旧实例在日志里对上是谁接的班。
    """
    if not token:
        return
    path = restart_marker_path(token)
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(f"{os.getpid()}\n{time.time():.3f}\n{sys.argv}\n")
        logging.getLogger("linx").info(
            "重启握手：新实例已就绪 token=%s pid=%s", token, os.getpid()
        )
    except OSError:
        logging.getLogger("linx").exception("重启握手标记写入失败（token=%s）", token)


def wait_for_port_free(port: int, seconds: float) -> bool:
    """等待端口释放。超时或系统保留段都返回 False，但**不阻止**后续启动。

    重启链路里老进程会先 ``app.stop()`` 主动放端口，这个等待只是给 OS
    一个收尾窗口；真有别的程序占着端口时，仍然要让引擎按正常路径报错，
    用户才能在设置里改端口。
    """
    if seconds <= 0:
        return True
    log = logging.getLogger("linx")
    deadline = time.monotonic() + seconds
    waited = False
    while True:
        free, reason, exc = _port_probe(port)
        if free:
            if waited:
                log.info("端口 %s 已释放，继续启动", port)
            return True
        # Windows 10013 = 以禁止访问的方式 attempted to bind；端口落在系统
        # 保留段时等再久也没用，别让用户白等 20 秒。
        if getattr(exc, "winerror", None) == 10013:
            log.error("端口 %s 属于系统保留段，等待不会解决：%s", port, reason)
            return False
        left = deadline - time.monotonic()
        if left <= 0:
            log.warning("等待端口 %s 释放超时（%.1f 秒）：%s", port, seconds, reason)
            return False
        if not waited:
            log.info("端口 %s 暂不可用，等待旧实例释放（最多 %.1f 秒）", port, seconds)
        waited = True
        time.sleep(min(0.25, left))


# --------------------------------------------------------------------------
# 无头模式
# --------------------------------------------------------------------------


def run_headless(args: argparse.Namespace) -> int:
    """只跑引擎：打印事件、收文件，Ctrl+C 退出。

    这个模式不只是"调试用"——把复写版丢到一台常开的 Linux 机器上当
    文件中转站，是完全可用的用法。
    """
    from linx.core.engine import EngineCallbacks, LinxEngine
    from linx.store.config import Settings
    from linx.store.history import History

    settings = Settings.load()
    if args.port:
        settings.port = args.port
    if args.name:
        settings.user_name = args.name
    settings.auto_accept_files = True  # 无头模式下没法弹窗确认
    if args.wait_port:
        wait_for_port_free(int(settings.port), args.wait_port)

    log = logging.getLogger("linx.headless")

    def _print(text: str) -> None:
        log.info(text)

    callbacks = EngineCallbacks(
        peer_online=lambda p: _print(f"[上线] {p.display_name} @ {p.ip}"),
        peer_offline=lambda p: _print(f"[下线] {p.display_name} @ {p.ip}"),
        message=lambda m: _print(
            f"[消息] {m.direction.value} {m.peer_ip}: {m.preview()}"
        ),
        transfer=lambda t: _print(
            f"[传输] {t.attachment.name} {t.percent:.0f}% ({t.state.value})"
        ),
        log=_print,
    )

    engine = LinxEngine(settings, history=History(), callbacks=callbacks)
    engine.start()
    log.info("无头模式运行中，端口 %s，按 Ctrl+C 退出", engine.port)

    try:
        signal.pause() if hasattr(signal, "pause") else _wait_forever()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        engine.stop()
        engine.history.flush()
    return 0


def _wait_forever() -> NoReturn:
    import time

    while True:
        time.sleep(3600)


# --------------------------------------------------------------------------
# 命令行接口（原版 feiq.exe msg:*.xml / userxml:*.xml）
# --------------------------------------------------------------------------


def run_command(args: argparse.Namespace, command) -> int:
    """跑一条命令行命令：起一个**短命**的引擎，发完就退出。

    为什么不是"把命令投给已经在跑的实例"：那需要一套本地 IPC（原版是用
    窗口消息做的，Windows 专属）。跨平台没有便宜的等价物，而"自己起一个、
    干完就走"既好实现又好测 —— 代价是同一个端口不能同时开两个实例，
    所以命令行接口期间**必须先关掉图形界面**（端口占用会直接报出来）。
    """
    from linx import cli

    from PySide6.QtWidgets import QApplication

    from linx.core.application import LinxApp

    qapp = QApplication(sys.argv[:1])  # LinxApp 是 QObject，必须有 QApplication
    qapp.setApplicationName("LinX")

    app = LinxApp()
    if args.port:
        app.settings.port = args.port
    if args.name:
        app.settings.user_name = args.name
    app.settings.auto_accept_files = True  # 命令行模式下没法弹窗确认

    log = logging.getLogger("linx.cli")
    if not app.start():
        error = f"引擎启动失败（端口 {app.settings.port} 可能被占用）"
        log.error(error)
        sys.stderr.write(error + "\n")
        return 1
    try:
        return cli.execute(
            app,
            command,
            version=__version__,
            timeout=cli.RESOLVE_TIMEOUT if args.timeout is None else args.timeout,
            linger=cli.LINGER_SECONDS if args.linger is None else args.linger,
            logger=log.info,
        )
    except cli.CliError as exc:
        log.error("%s", exc)
        sys.stderr.write(f"{exc}\n")
        return 1
    finally:
        # ★ 命令行接口**绝不回写配置**。
        #
        # `--port` / `--name` 是"这一次运行"的临时覆盖，不是用户改设置；而
        # `LinxApp.stop()` 会 `settings_manager.flush()` 把内存里的**全部**字段
        # 落盘。两者一叠加就成了陷阱：跑一次
        #     `LinX.exe userxml:... --port 32999`（冒烟测试的常规写法）
        # 就把正式配置的 port 永久改成 32999 —— 下次图形界面起来监听 32999，
        # 而飞秋生态全在 2425，于是"在线数 0、发现不了任何用户"，且界面上
        # 没有任何线索指向端口。这个坑真实发生过一次。
        app.shutdown(persist_settings=False)


# --------------------------------------------------------------------------
# 图形模式
# --------------------------------------------------------------------------


def apply_quit_policy(qapp, tray_available: bool) -> bool:
    """有托盘时，关掉最后一个窗口**不许**退出整个程序。

    ★★ 1.10.13（用户 2026-12-12，Linux）：主界面贴顶收起 → 打开单聊 →
    点单聊窗右上角关闭 → **整个软件退出了**。

    根因：贴顶收起时主窗在非 Windows 平台上被设成 ``Qt.Tool``（为了不进任务栏），
    而 Qt 的 ``quitOnLastWindowClosed`` **只统计普通窗口，不统计 Qt::Tool**。
    于是"最后一个普通窗口"就是刚被关掉的聊天窗 → Qt 触发 lastWindowClosed →
    整个应用退出。主窗明明还在（3px 边条）。

    有托盘时由我们自己控制退出（菜单「退出」/ 主窗关闭确认），关窗一律不退出；
    没有托盘时保持 Qt 默认行为（关最后一个窗口就退出），免得无路可退。
    """
    qapp.setQuitOnLastWindowClosed(not tray_available)
    return not tray_available


def run_gui(args: argparse.Namespace) -> int:
    from linx.ui import require_pyside

    require_pyside()

    from PySide6.QtWidgets import QApplication, QMessageBox, QSystemTrayIcon

    from linx.core.application import LinxApp
    from linx.ui import wintitle
    from linx.ui.main_window import MainWindow

    # Qt6 里高 DPI 缩放与高分辨率位图**始终开启**，这个属性已弃用。
    # 早期写过 QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)，
    # 每次启动都会刷一条 DeprecationWarning，现已移除。
    qapp = QApplication(sys.argv[:1])
    qapp.setApplicationName("LinX")
    qapp.setApplicationDisplayName(APP_DISPLAY_NAME)
    qapp.setOrganizationName("LinX")
    # ★ 1.9.8：Windows 平台插件会把 applicationDisplayName 追加到**每个**窗口的
    #   原生标题后面（"设置 - 邻讯"、"LinX 1.9.8 — PC - 邻讯"），原版没有这一段，
    #   窗口窄的时候还会被截断。装一个应用级过滤器把它们写回原样（§2.148）。
    wintitle.install(qapp)

    app = LinxApp()
    if args.port:
        app.settings.port = args.port
    if args.name:
        app.settings.user_name = args.name

    if args.no_tray:
        # 让主窗口自己知道不该依赖托盘（closeEvent 里有判断）
        app.settings.double_click_to_tray = False

    # ★ 1.9.80（§2.239）：重启时新进程可能比 OS 释放端口稍快；等一小会儿，
    # 避免又出现"新进程起来了但引擎降级、界面还是旧语言"的假重启。
    if args.wait_port:
        wait_for_port_free(int(app.settings.port), args.wait_port)

    started = app.start()
    if not started:
        # 端口被占用等致命错误：仍然把窗口显示出来，让用户在设置里改端口
        logging.getLogger("linx").error("引擎启动失败，仅显示界面")

    window = MainWindow(app)
    window.aboutToQuit.connect(app.shutdown)

    tray_available = (not args.no_tray) and QSystemTrayIcon.isSystemTrayAvailable()
    if not tray_available:
        logging.getLogger("linx").warning("当前环境没有系统托盘，关闭窗口将直接退出")
    apply_quit_policy(qapp, tray_available)

    show_immediately = not (args.minimized or app.settings.start_minimized)
    if show_immediately or window.tray is None:
        window.show()
    else:
        logging.getLogger("linx").info("已最小化到托盘启动")

    # 窗口已经建好（最小化启动也算就绪）→ 告诉旧实例"可以退了"
    write_restart_marker(args.restart_token)

    # ★ 诊断（2026-12-11 重启"没窗口"排查）：把主窗的真实状态写一行。
    #   之前只有"无 pid 的停止日志"，无法判断新实例究竟是没起来，
    #   还是起来了但窗口处于隐藏/收起状态。
    _geo = window.geometry()
    logging.getLogger("linx").info(
        "主窗状态 pid=%s visible=%s minimized=%s geometry=(%d,%d %dx%d) docked=%s",
        os.getpid(), window.isVisible(), window.isMinimized(),
        _geo.x(), _geo.y(), _geo.width(), _geo.height(),
        bool(getattr(window, "_docked", False)),
    )

    # ★ 测试钩子（生产不设此变量 = 完全不生效）：
    #   LINX_RESTART_AFTER=秒  → 启动后自动点一次「重启应用」。
    #   WSL/CI 里用它把重启链路跑成可复现的用例，不必人工点菜单。
    #   只在**首次启动**时生效：重启出来的子进程带 --restart-token，
    #   不会再次触发，避免无限重启。
    _auto_restart = os.environ.get("LINX_RESTART_AFTER", "").strip()
    if _auto_restart and not args.restart_token:
        try:
            _delay = float(_auto_restart)
        except ValueError:
            _delay = 0.0
        if _delay > 0:
            from PySide6.QtCore import QTimer as _QTimer

            _QTimer.singleShot(int(_delay * 1000), window.restart_app)
            logging.getLogger("linx").info(
                "测试钩子：%.1f 秒后自动执行「重启应用」", _delay
            )

    if not started:
        QMessageBox.warning(
            window,
            "端口被占用",
            f"无法监听端口 {app.settings.port}，你暂时收不到别人的消息。\n\n"
            "请在「工具 → 设置 → 网络设置」里换一个端口后重启。",
        )

    # 保证退出时一定落盘
    qapp.aboutToQuit.connect(app.shutdown)
    code = qapp.exec()
    # ★ 退出时留一行带 pid 的记录：重启时新旧实例写同一个日志文件，
    #   没有 pid 根本分不清"是谁在退"（2026-12-11 排查踩过）。
    logging.getLogger("linx").info(
        "事件循环结束 pid=%s code=%s，准备退出", os.getpid(), code
    )
    return code


# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    from linx import cli

    raw = list(sys.argv[1:] if argv is None else argv)

    # 命令行接口要在 argparse 之前认出来 —— ``msg:mail.xml`` 在 argparse 眼里
    # 是个"多余的未知参数"，会直接报错退出。
    try:
        command = cli.parse_argv(raw)
    except cli.CliError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    if command is not None:
        args = build_parser().parse_args([a for a in raw if not cli.is_command_token(a)])
        log_path = setup_logging(args.verbose, args.quiet)
        install_crash_handlers(log_path)
        logging.getLogger("linx").info("命令行接口:%s", command.raw)
        return run_command(args, command)

    args = build_parser().parse_args(raw)
    log_path = setup_logging(args.verbose, args.quiet)
    install_crash_handlers(log_path)
    logging.getLogger("linx").info(
        "%s %s 启动（Python %s，平台 %s）",
        APP_DISPLAY_NAME, __version__, sys.version.split()[0], sys.platform,
    )

    if args.headless:
        return run_headless(args)
    return run_gui(args)


if __name__ == "__main__":
    raise SystemExit(main())
