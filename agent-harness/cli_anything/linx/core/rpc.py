"""daemon 与 CLI 之间的 RPC：一行一个 JSON（``\\n`` 分隔）。

用 TCP + 随机端口 + 随机 token，会话信息落在 ``%TEMP%/linx-harness/session.json``。
之所以不用 AF_UNIX：Windows 旧版本与部分 Python 构建支持不稳定，TCP 回环够用且
顺手能在 WSL/容器里复用。
"""

from __future__ import annotations

import json
import os
import socket
import tempfile
import time
from typing import Any, Optional

SESSION_DIR = os.path.join(tempfile.gettempdir(), "linx-harness")
SESSION_FILE = os.path.join(SESSION_DIR, "session.json")


def session_path() -> str:
    os.makedirs(SESSION_DIR, exist_ok=True)
    return SESSION_FILE


def write_session(info: dict[str, Any]) -> None:
    path = session_path()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(info, fh)
    os.replace(tmp, path)


def read_session() -> Optional[dict[str, Any]]:
    try:
        with open(session_path(), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None


def clear_session() -> None:
    try:
        os.remove(session_path())
    except OSError:
        pass


class RpcError(RuntimeError):
    """daemon 侧抛出的业务错误（原样带回 CLI）。"""


def call(cmd: str, timeout: float = 20.0, **args: Any) -> Any:
    """向 daemon 发一条命令，返回 ``data``；失败抛 :class:`RpcError`。"""
    info = read_session()
    if not info:
        raise RpcError("没有运行中的 daemon，请先执行：linx-harness daemon start")
    payload = json.dumps({"cmd": cmd, "args": args}, ensure_ascii=False).encode()
    with socket.create_connection(("127.0.0.1", int(info["port"])), timeout=timeout) as sock:
        sock.sendall(payload + b"\n")
        buf = b""
        while b"\n" not in buf:
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
    if not buf.strip():
        raise RpcError("daemon 没有返回任何数据（可能已崩溃）")
    reply = json.loads(buf.split(b"\n", 1)[0].decode())
    if not reply.get("ok"):
        raise RpcError(str(reply.get("error") or "未知错误"))
    return reply.get("data")


def wait_ready(deadline: float = 30.0) -> dict[str, Any]:
    """等 daemon 把会话文件写出来（启动是异步的）。"""
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        info = read_session()
        if info:
            try:
                if call("ping", timeout=2.0).get("pong"):
                    return info
            except (RpcError, OSError, json.JSONDecodeError):
                pass
        time.sleep(0.2)
    raise RpcError("daemon 启动超时")
