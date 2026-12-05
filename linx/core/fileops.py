"""本地文件操作：移入回收站 / 永久删除。

聊天区「接收完成」那行的四个链接里有两个是删文件（原版就是这个布局，见
README §2.70），所以要有"可恢复的删除"和"不可恢复的删除"两种：

* :func:`move_to_trash` —— 交给系统的回收站（Windows ``SHFileOperationW`` +
  ``FOF_ALLOWUNDO``；Linux 走 ``gio trash`` / ``trash-put``）。用户误点了还能捡回来。
* :func:`delete_forever` —— 真删。**调用方必须先确认**，这里只负责动手。

跨平台三原则（§2.45）：专有 API 先判断平台再调，"平台不支持"和"操作失败"
分开报。两个函数都返回 ``(ok, 原因)``，不抛异常 —— 界面层要拿原因回显。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

__all__ = ["move_to_trash", "delete_forever"]


def _windows_trash(path: str) -> tuple[bool, str]:
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            # pFrom / pTo 是**双 NUL 结尾**的多字符串，不能声明成 LPCWSTR 就算完 ——
            # 这里用 LPCWSTR 但自己补 "\\0\\0"（实测这样最省事且行为正确）
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_uint16),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    FO_DELETE = 0x0003
    FOF_SILENT = 0x0004
    FOF_NOCONFIRMATION = 0x0010
    FOF_ALLOWUNDO = 0x0040
    FOF_NOERRORUI = 0x0400

    op = SHFILEOPSTRUCTW()
    op.wFunc = FO_DELETE
    op.pFrom = os.path.abspath(path) + "\0\0"
    op.pTo = None
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
    try:
        rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))  # type: ignore[attr-defined]
    except (AttributeError, OSError) as exc:  # 非 Windows 或 API 不可用
        return False, f"系统调用失败：{exc}"
    if rc != 0:
        return False, f"系统拒绝移入回收站（错误码 {rc}）"
    if op.fAnyOperationsAborted:
        return False, "操作被取消"
    return True, ""


def _linux_trash(path: str) -> tuple[bool, str]:
    last = "没有可用的回收站工具（需要 gio 或 trash-put）"
    for cmd in (["gio", "trash", path], ["trash-put", path]):
        try:
            done = subprocess.run(cmd, capture_output=True, timeout=20)
        except FileNotFoundError:
            continue
        except (OSError, subprocess.SubprocessError) as exc:
            last = f"{cmd[0]} 执行失败：{exc}"
            continue
        if done.returncode == 0:
            return True, ""
        msg = done.stderr.decode("utf-8", "replace").strip()
        last = f"{cmd[0]} 返回 {done.returncode}：{msg}"
    return False, last


def move_to_trash(path: str) -> tuple[bool, str]:
    """把文件/文件夹移到系统回收站（可恢复）。"""
    if not path or not os.path.exists(path):
        return False, "文件已经不在了"
    if sys.platform == "win32":
        return _windows_trash(path)
    if sys.platform.startswith("linux"):
        return _linux_trash(path)
    return False, "当前平台不支持移入回收站"


def delete_forever(path: str) -> tuple[bool, str]:
    """直接删除（不进回收站）。**调用方必须先让用户确认。**"""
    if not path or not os.path.exists(path):
        return False, "文件已经不在了"
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.remove(path)
    except OSError as exc:
        return False, str(exc)
    return True, ""
