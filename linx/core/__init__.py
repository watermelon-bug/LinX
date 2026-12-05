"""业务编排层。

  * :mod:`engine`      —— ``LinxEngine``：把协议服务、文件传输、持久化缝在一起
  * :mod:`discovery`   —— ``PresenceTracker``：在线状态心跳与离线判定
  * :mod:`application` —— ``LinxApp``：持有引擎与 UI 之间的桥（Qt 信号）

``engine`` 与 ``discovery`` **不依赖任何 GUI 库**，可以在服务器或
纯脚本环境中使用；只有 ``application`` 引入了 Qt。这样协议逻辑的
测试与自动化完全不依赖图形环境。
"""

from .discovery import PresenceTracker
from .engine import LinxEngine, EngineCallbacks

__all__ = [
    "LinxEngine",
    "EngineCallbacks",
    "PresenceTracker",
]
