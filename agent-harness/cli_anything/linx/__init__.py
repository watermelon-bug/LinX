"""LinX agent harness —— 把邻讯（PySide6 IM）变成 Agent 可驱动的 CLI。

设计要点：
  * **真实后端**：daemon 里跑的就是 LinX 本体（LinxApp + MainWindow + ChatWindow），
    不做任何替身；CLI 只是通过本机 RPC 驱动它。
  * **真实报文路径**：``inject`` 走 :meth:`LinxService._on_datagram`，也就是生产代码
    解析/分发报文的那条路，而不是另写一套模拟。
  * **真实光标**：``cursor`` 用 Win32 ``SetCursorPos`` 移动系统光标，再读
    ``QApplication.overrideCursor()`` —— 这正是"边缘双箭头残留"这类问题的判据。
"""

__version__ = "0.1.0"
SOFTWARE = "linx"
