"""LinX —— 局域网即时通讯客户端，与 IPMSG / FeiQ 协议**互操作**。

协议依据：IP Messenger 官方规范 Draft-9，加上对端私有扩展的**行为观察**
（黑盒抓包 + 互操作试验）。本项目为**独立实现**，不包含来自任何第三方
程序的源代码、二进制或资源文件。

分层结构::

    linx.protocol   协议编解码（报文 / 常量 / 附件），无副作用，可单测
    linx.model      纯数据模型（Peer / Message / TransferTask）
    linx.net        UDP 成员发现 + TCP 文件传输，只搬字节不懂语义
    linx.store      持久化（JSON 配置 + SQLite 聊天记录）
    linx.core       业务编排（引擎 / 在线状态跟踪 / 应用主控）
    linx.ui         PySide6 界面层（可替换，与 core 通过回调解耦）

许可证：MIT。飞秋原程序为闭源商业软件，本项目仅复用其公开协议行为，
不包含任何来自原程序的二进制代码或资源文件。
"""

__version__ = "1.10.10"
__author__ = "LinX Contributors"

APP_NAME = "LinX"
APP_DISPLAY_NAME = "邻讯"
APP_ID = "linx"

#: 界面/标题栏上显示的产品名 —— **英文名 + 版本号**（用户 2026-11-18 要求）
APP_TITLE = f"{APP_NAME} {__version__}"

#: 对外声明的客户端版本，会写入报文的扩展段供对方显示
CLIENT_VERSION = f"LinX {__version__}"

__all__ = [
    "__version__",
    "APP_TITLE",
    "APP_NAME",
    "APP_DISPLAY_NAME",
    "APP_ID",
    "CLIENT_VERSION",
]
