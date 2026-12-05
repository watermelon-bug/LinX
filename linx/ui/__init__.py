"""PySide6 界面层。

界面层只做两件事：**渲染状态** 和 **转发意图**。

它不直接调用 ``linx.net`` / ``linx.store`` 的任何东西 —— 所有动作都通过
:class:`~linx.core.application.LinxApp` 中转。这样做的代价是多一层转发，
收益是：

  * 核心逻辑可以被无头测试（见 ``tests/``），不依赖图形环境；
  * 换 UI 框架（Qt → tkinter / Web / CLI）不影响协议与存储；
  * 线程边界清晰，Qt 控件永远不会被网络线程触碰。

模块分工：

  theme           皮肤/配色/QSS 生成
  icons           自绘单色矢量图标（工具条用，无资源文件）
  widgets         头像、状态灯、表情面板（带分组标签）
  emoticons       表情报文码表 / 自定义表情 / **表情分组**（纯逻辑，无 Qt）
  emoticon_manager 表情管理窗（分组的新增/改名/删除/移动/导入/导出）
  message_view    消息区：原版那种连续文本流（只读 QTextEdit）
  peer_tree       左侧好友列表（分组/搜索/排序/右键/拖放）
  chat_window     聊天窗口（消息、输入、表情、抖动、截图入口；收发文件走右下/右上队列）
  transfer_panel  文件传输面板（完整/紧凑两种形态；紧凑形态兼作收发队列）
  transfer_monitor 文件传送监视窗（完整形态 + 限速值 / 应用限速值）
  history_viewer  聊天记录查看与搜索
  settings_dialog 设置
  screenshot      截图 + 标注
  tray            系统托盘
  main_window     主窗口（装配全部）
"""

from __future__ import annotations

__all__ = [
    "theme",
    "icons",
    "widgets",
    "emoticons",
    "emoticon_manager",
    "message_view",
    "peer_tree",
    "chat_window",
    "transfer_panel",
    "transfer_monitor",
    "history_viewer",
    "settings_dialog",
    "screenshot",
    "tray",
    "main_window",
]


def require_pyside() -> None:
    """在导入 UI 模块前给出友好提示，而不是抛一句 ModuleNotFoundError。"""
    try:
        import PySide6  # noqa: F401
    except ImportError as exc:  # pragma: no cover - 环境相关
        raise SystemExit(
            "界面层需要 PySide6。请先安装依赖：\n"
            "    pip install -r requirements.txt\n"
            "或用国内镜像：\n"
            "    pip install -r requirements.txt "
            "-i https://mirrors.aliyun.com/pypi/simple/"
        ) from exc
