"""纯数据模型层。

这一层的类都是 ``dataclass``，没有行为副作用（除少量计算属性），
因此可以随意序列化、深拷贝、丢进队列跨线程传递。
"""

from .message import (
    Conversation,
    Direction,
    Message,
    MessageKind,
    MessageState,
    TransferState,
    TransferTask,
)
from .peer import Peer, PeerGroup

__all__ = [
    "Conversation",
    "Direction",
    "Message",
    "MessageKind",
    "MessageState",
    "TransferState",
    "TransferTask",
    "Peer",
    "PeerGroup",
]
