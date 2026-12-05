"""去掉 Windows 原生标题栏里 Qt 自动追加的 ``" - 邻讯"``（§2.148）。

## 为什么要这个

Windows 平台插件在 ``QWindowsWindow::formatWindowTitle()`` 里干了一件事：

```cpp
QString fullTitle = title;
const QString appName = QGuiApplication::applicationDisplayName();
if (!appName.isEmpty() && !fullTitle.contains(appName))
    fullTitle += " - " + appName;      // ← 就是这一段
```

所以 ``setWindowTitle("设置")`` 之后，``GetWindowTextW`` 读到的是 **``设置 - 邻讯``**。
实测（``tools/_probe_frame.py``）::

    Qt windowTitle()      = '与多人对话中---(在线人数: 2)'
    原生 GetWindowTextW() = '与多人对话中---(在线人数: 2) - 邻讯'

原版客户端没有这一段；而且窗口一窄就被截断（用户："标题栏显示不全"）。

## 为什么不直接把 applicationDisplayName 清掉

那样得连 ``applicationName`` 一起清空（``applicationDisplayName()`` 会回落到它，
不清就变成 ``" - LinX"`` / ``" - python"``），而 ``QStandardPaths`` / ``QSettings``
的默认路径全靠 ``applicationName`` —— 为一个标题去动全局标识不值得。

## 做法

Qt 已经把原生标题写坏了，我们就在**它写完之后**按 ``windowTitle()`` 再写回去。
两条路径都要兜：① 标题变了（``WindowTitleChange``）；② 窗口刚显示
（``Show`` —— 创建前设的标题在 ``show_sys`` 里会再追加一次）。

``main.py`` 启动时调一次 :func:`install`；单个窗口也可以自己调
:func:`strip_app_suffix`（测试与出图脚本不走 ``main.py``）。
"""

from __future__ import annotations

import logging
import sys

from PySide6.QtCore import QEvent, QObject, QTimer
from PySide6.QtWidgets import QWidget

log = logging.getLogger(__name__)

#: 平台插件用的分隔符（``" - "``，两侧各一个半角空格）
SUFFIX_SEPARATOR = " - "


def strip_app_suffix(widget: QWidget) -> None:
    """把某个顶层窗口的原生标题改成 ``widget.windowTitle()`` 的原样。

    失败一律吞掉：标题多一段后缀不影响功能，绝不因为这里抛异常打断打开窗口。
    """
    if not sys.platform.startswith("win"):
        return
    if widget is None or not widget.isWindow():
        return
    # 窗口还没创建（``windowHandle()`` 为 None）时没有 HWND 可写；
    # 那种情况由 ``Show`` 那一路补。
    if widget.windowHandle() is None:
        return
    try:
        import ctypes

        ctypes.windll.user32.SetWindowTextW(
            ctypes.c_void_p(int(widget.winId())),
            ctypes.c_wchar_p(widget.windowTitle()),
        )
    except Exception:                                  # noqa: BLE001
        log.debug("原生标题改写失败", exc_info=True)


class _TitleGuard(QObject):
    """应用级事件过滤器：顶层窗口的标题一变（或一显示）就纠正原生标题。"""

    def eventFilter(self, obj, event):                 # noqa: N802 - Qt 命名
        etype = event.type()
        if not isinstance(obj, QWidget) or not obj.isWindow():
            return False
        if etype == QEvent.WindowTitleChange:
            strip_app_suffix(obj)
        elif etype == QEvent.Show:
            # Show 到达时原生窗口可能还没建好 ⇒ 推到本轮事件循环之后再写。
            # ★ 第三个参数传 obj 当 context：窗口提前销毁时 Qt 会自动作废这次调用
            #   （别用裸 lambda，见 MEMORY 里"长生命周期信号不用 lambda"）。
            QTimer.singleShot(0, obj, lambda w=obj: strip_app_suffix(w))
        return False


#: 挂上去的那个过滤器（保持引用，否则会被 GC 掉，事件就不再经过它）
_guard: _TitleGuard | None = None


def install(app) -> None:
    """给整个应用装一次；重复调用无害（已经装过就直接返回）。"""
    global _guard
    if not sys.platform.startswith("win"):
        return
    if _guard is not None:
        return
    _guard = _TitleGuard(app)
    app.installEventFilter(_guard)


def uninstall(app) -> None:
    """摘掉（只给测试用；正常进程活到退出，不需要摘）。"""
    global _guard
    if _guard is None:
        return
    app.removeEventFilter(_guard)
    _guard.deleteLater()
    _guard = None
