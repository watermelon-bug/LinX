"""网络层：UDP 报文收发 + TCP 文件传输。

  * :mod:`transport` —— UDP 套接字、多网卡广播、网卡枚举
  * :mod:`service`   —— 命令路由（收到什么报文该做什么）
  * :mod:`transfer`  —— TCP 文件发送服务与接收器

设计原则：这一层只暴露回调，不假设上层是 UI 还是 CLI。
"""

from .service import LinxService
from .transfer import (
    FileReceiver,
    FileServer,
    safe_local_name,
    safe_relative_path,
    unique_path,
    unique_relative_path,
)
from .transport import (
    Interface,
    UdpTransport,
    list_interfaces,
    primary_mac,
    split_target,
)

__all__ = [
    "LinxService",
    "FileReceiver",
    "FileServer",
    "safe_local_name",
    "safe_relative_path",
    "unique_path",
    "unique_relative_path",
    "Interface",
    "UdpTransport",
    "list_interfaces",
    "primary_mac",
    "split_target",
]
