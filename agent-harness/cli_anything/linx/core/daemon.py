"""LinX harness daemon：进程里跑**真实的邻讯**，通过本机 RPC 接受命令。

为什么必须常驻：聊天窗、``QApplication.overrideCursor``、窗口几何都是进程内状态，
一次性子进程既拿不到也测不了。daemon 里所有命令都在 Qt 主线程执行（服务器线程
只负责收发与排队），避免跨线程碰 QWidget。
"""

from __future__ import annotations

import json
import os
import queue
import socket
import sys
import threading
import time
from typing import Any, Optional

from . import rpc


class Daemon:
    def __init__(self, *, src: str, home: str, port: int, headless: bool,
                 show: bool) -> None:
        self.src = os.path.abspath(src)
        self.home = os.path.abspath(home)
        self.port = int(port)
        self.headless = headless
        self.show = show
        self._queue: "queue.Queue[tuple[dict, socket.socket]]" = queue.Queue()
        self._server: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._packet_no = int(time.time()) % 100000
        self.app = None            # LinxApp
        self.window = None         # MainWindow
        self.qt = None

    # ------------------------------------------------------------------
    # 启动
    # ------------------------------------------------------------------

    def run(self) -> int:
        sys.path.insert(0, self.src)
        os.environ["LINX_HOME"] = self.home
        if self.headless:
            os.environ["QT_QPA_PLATFORM"] = "offscreen"

        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication

        # 日志落到 home/data/linx.log —— 与正式运行一致，harness 的 log 命令才能取证
        import logging
        log_dir = os.path.join(self.home, "data")
        os.makedirs(log_dir, exist_ok=True)
        logging.basicConfig(
            filename=os.path.join(log_dir, "linx.log"),
            level=logging.INFO,
            format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
            encoding="utf-8",
            force=True,
        )
        self.qt = QApplication([])
        # ★ 补：默认"最后一个窗口关闭就退出"会让测试中途掉线（CLI 关掉唯一
        #   的聊天窗 → 整个 daemon 退出 → 后续命令连不上）。
        self.qt.setQuitOnLastWindowClosed(False)
        from linx.core.application import LinxApp
        from linx.ui.main_window import MainWindow

        self.app = LinxApp()
        self.app.settings.port = self.port
        if not self.app.start():
            print("引擎启动失败", file=sys.stderr)
            return 2
        self.window = MainWindow(self.app)
        # 记录通知调用（测试"聊天窗开着就不弹通知"用）
        self._toasts: list[dict] = []
        _orig_toast = self.window._toast  # noqa: SLF001

        def _rec_toast(title, body="", **kw):
            shown = _orig_toast(title, body, **kw)
            if shown is not False:          # False = 被"聊天窗已开"抑制
                self._toasts.append({"title": str(title), "body": str(body)})
            return shown

        self.window._toast = _rec_toast  # type: ignore[method-assign]  # noqa: SLF001
        if self.show:
            self.window.show()

        self._start_server()
        rpc.write_session({
            "port": self._server.getsockname()[1],
            "pid": os.getpid(),
            "src": self.src,
            "home": self.home,
            "headless": self.headless,
            "version": __import__("linx").__version__,
        })

        # 主线程泵：每 20ms 取一条命令执行
        timer = QTimer(self.qt)
        timer.setInterval(20)
        timer.timeout.connect(self._drain)
        timer.start()
        self._timer = timer
        code = self.qt.exec()
        try:
            self.app.shutdown()
        except Exception:                                    # noqa: BLE001
            pass
        rpc.clear_session()
        return int(code)

    def _start_server(self) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        self._server = srv
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _accept_loop(self) -> None:
        assert self._server is not None
        while True:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._read_one, args=(conn,), daemon=True).start()

    def _read_one(self, conn: socket.socket) -> None:
        try:
            buf = b""
            while b"\n" not in buf:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                buf += chunk
            req = json.loads(buf.split(b"\n", 1)[0].decode())
            self._queue.put((req, conn))
        except Exception:                                    # noqa: BLE001
            conn.close()

    def _drain(self) -> None:
        while True:
            try:
                req, conn = self._queue.get_nowait()
            except queue.Empty:
                return
            try:
                data = self._dispatch(req)
                reply = {"ok": True, "data": data}
            except Exception as exc:                          # noqa: BLE001
                reply = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            try:
                conn.sendall(json.dumps(reply, ensure_ascii=False).encode() + b"\n")
            except OSError:
                pass
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # 命令分发
    # ------------------------------------------------------------------

    def _dispatch(self, req: dict) -> Any:
        cmd = str(req.get("cmd") or "")
        args = dict(req.get("args") or {})
        handler = getattr(self, f"_cmd_{cmd}", None)
        if handler is None:
            raise ValueError(f"未知命令：{cmd}")
        return handler(**args)

    def _cmd_ping(self) -> dict:
        return {"pong": True, "pid": os.getpid()}

    def _cmd_status(self) -> dict:
        win = self.window
        return {
            "version": __import__("linx").__version__,
            "port": self.port,
            "headless": self.headless,
            "peers": len(self.app.engine.known_contacts()),
            "chat_windows": sorted(win.chat_windows),
            "docked": bool(getattr(win, "_docked", False)),
            "settings": {
                "always_on_top": bool(self.app.settings.always_on_top),
                "auto_hide_dock": bool(self.app.settings.auto_hide_dock),
                "download_dir": self.app.settings.download_dir,
            },
        }

    def _cmd_peers(self) -> list:
        return [
            {"ip": p.ip, "name": p.display_name, "host": p.host,
             "online": bool(self.app.is_online(p.ip))}
            for p in self.app.engine.known_contacts()
        ]

    def _cmd_windows(self) -> list:
        out = []
        for ip, w in self.window.chat_windows.items():
            geo = w.geometry()
            out.append({
                "ip": ip, "title": w.windowTitle(), "visible": w.isVisible(),
                "x": geo.x(), "y": geo.y(), "w": geo.width(), "h": geo.height(),
            })
        return out

    def _cmd_chat_open(self, ip: str) -> dict:
        win = self.window.open_chat(ip)
        geo = win.geometry()
        return {"ip": ip, "title": win.windowTitle(), "visible": win.isVisible(),
                "x": geo.x(), "y": geo.y(), "w": geo.width(), "h": geo.height()}

    def _cmd_chat_close(self, ip: str) -> dict:
        win = self.window.chat_windows.get(ip)
        if win is None:
            return {"ip": ip, "closed": False}
        win.close()
        return {"ip": ip, "closed": True}

    # ---- 报文注入 ----------------------------------------------------

    def _send_packet(self, command: int, extra: str, ip: str, user: str,
                     host: str, options: int = 0) -> dict:
        from linx.protocol import packet as pkt
        from linx.protocol.constants import feiq_version_string

        self._packet_no += 1
        data = pkt.Packet(
            packet_no=self._packet_no,
            command=int(command) | int(options),
            sender_name=user,
            sender_host=host,
            extra=extra,
            version=feiq_version_string("001122334455"),
        ).to_bytes("gbk")
        service = self.app.engine.service
        service._on_datagram(data, (ip, 2425))   # noqa: SLF001 - 生产解析路径
        return {"sent": True, "bytes": len(data), "command": int(command), "ip": ip}

    def _cmd_inject(self, command: int, ip: str = "192.0.2.10",
                    user: str = "Probe", host: str = "PROBE-PC",
                    extra: str = "", options: int = 0) -> dict:
        return self._send_packet(command, extra, ip, user, host, options)

    def _cmd_message(self, ip: str = "192.0.2.10", text: str = "hello",
                     user: str = "Probe", host: str = "PROBE-PC") -> dict:
        """模拟对端发一条普通文本（SENDMSG 0x20）。"""
        from linx.protocol.constants import Command
        return self._send_packet(int(Command.SENDMSG), text, ip, user, host)

    def _cmd_open_you(self, ip: str = "192.0.2.10", user: str = "Probe",
                      host: str = "PROBE-PC") -> dict:
        """模拟对端双击我们（OPEN_YOU 0x77）。"""
        from linx.protocol.constants import Command
        return self._send_packet(int(Command.OPEN_YOU), "", ip, user, host)

    def _cmd_say(self, ip: str, text: str = "harness") -> dict:
        """从本机真的发一条文本给对方（走引擎，其他客户端会弹窗/提示）。"""
        msg = self.app.send_text(ip, text)
        return {"sent": bool(msg), "ip": ip, "text": text}

    def _cmd_knock(self, ip: str = "192.0.2.10") -> dict:
        from linx.protocol.constants import Command
        return self._send_packet(int(Command.KNOCK), "", ip, "Probe", "PROBE-PC")

    # ---- 光标 / 停靠 --------------------------------------------------

    def _cursor_state(self) -> dict:
        from PySide6.QtGui import QCursor
        from PySide6.QtWidgets import QApplication

        pos = QCursor.pos()
        widget = None
        try:
            widget = QApplication.widgetAt(pos)
        except Exception:                                    # noqa: BLE001
            pass
        ov = QApplication.overrideCursor()
        return {
            "x": pos.x(), "y": pos.y(),
            "override": ov.shape().name if ov is not None else None,
            "widget": (widget.objectName() or type(widget).__name__) if widget else None,
        }

    def _cmd_cursor(self, x: int, y: int, settle_ms: int = 120) -> dict:
        """把**系统光标**移到 (x, y)，等界面处理完，再回报光标状态。"""
        if self.headless:
            raise RuntimeError("headless 模式没有真实光标，请用 daemon start --show")
        import ctypes
        ctypes.windll.user32.SetCursorPos(int(x), int(y))  # type: ignore[attr-defined]
        end = time.monotonic() + settle_ms / 1000.0
        while time.monotonic() < end:
            self.qt.processEvents()
            time.sleep(0.01)
        return self._cursor_state()

    def _cmd_cursor_state(self) -> dict:
        return self._cursor_state()

    def _cmd_dock_state(self) -> dict:
        from PySide6.QtCore import Qt
        win = self.window
        return {
            "is_tool": win.windowType() == Qt.Tool,
            "ex_tool": self._ex_tool_window(win),
            "visible": win.isVisible(),
            "docked": bool(getattr(win, "_docked", False)),
            "y": win.y(), "height": win.height(),
            "screen_top": win._screen_top(),      # noqa: SLF001
            "geometry": [win.x(), win.y(), win.width(), win.height()],
        }

    @staticmethod
    def _ex_tool_window(win) -> bool:
        """Windows：该窗口是否带 WS_EX_TOOLWINDOW（= 不在任务栏出现）。"""
        if os.name != "nt" or win is None:
            return False
        try:
            import ctypes

            user32 = ctypes.windll.user32                # type: ignore[attr-defined]
            hwnd = int(win.winId())
            if not hwnd:
                return False
            get_long = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
            return bool(int(get_long(hwnd, -20)) & 0x80)
        except Exception:                                # noqa: BLE001
            return False

    def _cmd_dock_apply(self, docked: bool) -> dict:
        self.window._apply_dock_size(bool(docked))    # noqa: SLF001
        self.window._docked = bool(docked)            # noqa: SLF001
        return self._cmd_dock_state()

    def _cmd_dock_probe(self, x: int, y: int) -> dict:
        return {"x": x, "y": y,
                "hit": bool(self.window._is_on_dock_edge(int(x), int(y)))}  # noqa: SLF001

    # ---- 杂项 --------------------------------------------------------

    def _cmd_activate(self, ip: str) -> dict:
        """把某会话的聊天窗提到前台并激活（模拟用户点它）。"""
        win = self.window.chat_windows.get(ip)
        if win is None:
            raise ValueError(f"没有 {ip} 的聊天窗")
        win.show()
        win.raise_()
        win.activateWindow()
        self.qt.processEvents()
        return {"ip": ip, "active": self.qt.activeWindow() is win}

    def _cmd_activate_main(self) -> dict:
        """把主窗提到前台（让聊天窗变成"非活动"，模拟用户在别处干活）。"""
        self.window.show()
        self.window.raise_()
        self.window.activateWindow()
        self.qt.processEvents()
        return {"active_main": self.qt.activeWindow() is self.window}

    def _cmd_tray_double(self) -> dict:
        """模拟双击托盘图标。"""
        self.window._on_tray_double_click()          # noqa: SLF001
        self.qt.processEvents()
        return {
            "main_visible": self.window.isVisible(),
            "main_active": self.qt.activeWindow() is self.window,
            "docked": bool(getattr(self.window, "_docked", False)),
            "alerts": sorted(self.window._alert_keys),  # noqa: SLF001
            "active_title": (self.qt.activeWindow().windowTitle()
                             if self.qt.activeWindow() else ""),
        }

    def _cmd_subnet(
        self,
        add_range=None,
        remove_range=None,
        set_ranges=None,
        ip_list=None,
        batch_enabled=None,
        batch_size=None,
        batch_interval=None,
        ip_list_enabled=None,
        refresh: bool = False,
        wait: float = 0.0,
    ) -> dict:
        """网段好友IP设置：读写配置 + 返回展开数量与扫描统计（1.10.15）。"""
        from linx.net.subnet import build_targets

        app = self.app
        s = app.settings
        if set_ranges is not None:
            app.update_settings(extra_subnets=[str(x) for x in set_ranges])
        for item in add_range or []:
            app.add_subnet(str(item))                       # 非法值抛 ValueError → RPC 报错
        for item in remove_range or []:
            app.remove_subnet(str(item))
        if ip_list is not None:
            app.update_settings(subnet_ip_list=[str(x) for x in ip_list])
        if batch_enabled is not None:
            app.update_settings(subnet_batch_enabled=bool(batch_enabled))
        if batch_size is not None:
            app.update_settings(subnet_batch_size=int(batch_size))
        if batch_interval is not None:
            app.update_settings(subnet_batch_interval=float(batch_interval))
        if ip_list_enabled is not None:
            app.update_settings(subnet_ip_list_enabled=bool(ip_list_enabled))
        if refresh:
            app.refresh()
        if wait and wait > 0:
            import time

            time.sleep(float(wait))
        cfg = app.engine._subnet_scan_config()             # noqa: SLF001
        targets, truncated = build_targets(cfg)
        return {
            "ranges": list(s.extra_subnets),
            "ip_list": list(s.subnet_ip_list),
            "batch_enabled": bool(s.subnet_batch_enabled),
            "batch_size": int(s.subnet_batch_size),
            "batch_interval": float(s.subnet_batch_interval),
            "ip_list_enabled": bool(s.subnet_ip_list_enabled),
            "expanded": len(targets),
            "truncated": truncated,
            "stats": app.engine.subnet_stats(),
        }

    def _cmd_alerts(self, clear: bool = False) -> dict:
        """当前"等用户看"的会话 + 托盘是否在闪（headless 没有托盘）。"""
        tray = getattr(self.window, "tray", None)
        data = {
            "keys": sorted(self.window._alert_keys),      # noqa: SLF001
            "tray_present": tray is not None,
            "tray_blinking": bool(tray is not None and tray.is_blinking),
        }
        if clear:
            self.window._alert_keys.clear()               # noqa: SLF001
            if tray is not None:
                tray.stop_blinking()
        return data

    def _cmd_toasts(self, clear: bool = False) -> list:
        """返回记录到的 Windows 通知（可顺带清空）。"""
        rows = list(self._toasts)
        if clear:
            self._toasts.clear()
        return rows

    def _cmd_log_tail(self, n: int = 40) -> list:
        path = os.path.join(self.home, "data", "linx.log")
        if not os.path.exists(path):
            path = os.path.join(self.home, "linx.log")
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                return fh.read().splitlines()[-int(n):]
        except OSError:
            return []

    def _cmd_settings_set(self, **kw: Any) -> dict:
        for key, value in kw.items():
            if hasattr(self.app.settings, key):
                setattr(self.app.settings, key, value)
        return {"settings": {k: getattr(self.app.settings, k) for k in kw}}

    def _cmd_shutdown(self) -> dict:
        self.qt.quit()
        return {"bye": True}


def main(argv: Optional[list[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="LinX harness daemon")
    parser.add_argument("--src", default=os.environ.get("LINX_SRC", ""),
                        help="LinX 源码根目录")
    parser.add_argument("--home", default=os.environ.get("LINX_HOME", ""),
                        help="数据目录（默认临时目录，别污染真实数据）")
    parser.add_argument("--port", type=int, default=24250, help="IM 端口")
    parser.add_argument("--headless", action="store_true", help="offscreen，无真实窗口")
    parser.add_argument("--show", action="store_true", help="显示主窗（光标测试必需）")
    ns = parser.parse_args(argv)
    src = ns.src or os.getcwd()
    home = ns.home or os.path.join(os.path.dirname(rpc.SESSION_DIR), "linx-harness-home")
    os.makedirs(home, exist_ok=True)
    return Daemon(src=src, home=home, port=ns.port,
                  headless=bool(ns.headless), show=bool(ns.show)).run()


if __name__ == "__main__":
    raise SystemExit(main())
