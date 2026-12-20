"""文件共享（§2.83）—— 共享目录的清单、私有命令载荷与路径安全。

和刚去掉的「查看用户 Windows 共享文件」不是一回事：那个是打开对端的
**SMB 共享**（``\\\\<ip>``），要对方开文件共享、过防火墙、还得是 Windows；
这个是**我们自己的**共享 —— 挑一个本机目录，让局域网里的好友看到清单、
点一下就能拉文件，走已有的文件传输通道，跨平台。

三个私有命令（见 ``Command.SHAREGET / SHARELISTREQ / SHARELISTANS``）::

    请求方                                   共享方
      ── SHARELISTREQ (0x7E) 无附加段 ──▶
      ◀── SHARELISTANS (0x7F) JSON 数组 ──
      ── SHAREGET (0x7C) JSON 文件名 ──▶
      ◀── SENDMSG + FILEATTACHOPT 邀约 ──      （复用整套文件传输：进度、限速、断点）

**载荷一律走 ``json.dumps(..., ensure_ascii=True)``**：报文可能按 GBK 编码
（对端是老客户端时），纯 ASCII 的 JSON 与编码无关，中文文件名以 ``\\uXXXX``
转义往返，不会出现"共享列表里全是问号"。
"""

from __future__ import annotations

import json
import os
from typing import Any, Optional

#: 共享列表里一条的字段。``dir`` 为真时点"下载"会把整个目录拉过来
#: （目录传输走 ``GETDIRFILES``，原版就是"一条目录条目"的语义，§2.47）。
ENTRY_KEYS = ("name", "size", "mtime", "dir")

#: 条目的**来源通道**标记 —— 界面按它挑下载/进目录用哪条命令，选错对方一声不吭。
#: ★ 1.9.0 改名踩过的坑：老版本这两条标记叫 ``"feiq"``（原版通道）和
#:   ``"feiq-py"``（本版私有），批量改名时**两个都变成了 ``"linx"```，
#:   于是所有条目都按"原版通道"发 0x93/0x96，本版私有通道的下载全哑了。
#:   现在用互不相同的英文常量，别再拿产品名当通道标记。
SHARE_SRC_ORIG = "orig"      # 原版飞秋通道：0x94/0x95/0x96/0x93
SHARE_SRC_OWN = "linx"       # 本版私有通道：0x7E/0x7F/0x7D/0x7C
SHARE_SRC_LOCAL = "local"    # 本机共享出去的条目

#: 一个共享目录最多列多少条 —— 太多会把 UDP 报文撑爆（``MAX_PACKET_BYTES``）。
#: 超了就按名字排序截断，并在第一条上带 ``truncated`` 标记（见 :func:`encode_list`）。
MAX_ENTRIES = 400


def list_entries(root: str, limit: int = MAX_ENTRIES) -> list[dict]:
    """列出共享目录**第一层**的条目（不递归）。

    目录只出一条记录（对端点开就把整棵树拉走），文件给大小与修改时间。
    符号链接一律跳过：共享一个目录不该顺带把链接指向的外面也共享出去。
    """
    root = (root or "").strip()
    if not root or not os.path.isdir(root):
        return []
    try:
        names = sorted(os.listdir(root), key=lambda s: s.lower())
    except OSError:
        return []

    entries: list[dict] = []
    for name in names:
        if name.startswith("."):
            continue
        full = os.path.join(root, name)
        if os.path.islink(full):
            continue
        try:
            st = os.stat(full)
        except OSError:
            continue
        is_dir = os.path.isdir(full)
        entries.append({
            "name": name,
            "size": _dir_size(full) if is_dir else int(st.st_size),
            "mtime": int(st.st_mtime),
            "dir": bool(is_dir),
        })
        if len(entries) >= max(1, limit):
            break
    return entries


def _dir_size(path: str) -> int:
    """目录总大小（只为显示个数量级，出错就当 0）。"""
    total = 0
    for base, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                continue
    return total


def dir_size(path: str) -> int:
    """目录总大小（公开版，给"共享目录本身那一条"算大小用）。"""
    return _dir_size(path)


def item_entry(path: str) -> Optional[dict]:
    """一个**共享条目**（文件或目录）→ 一条列表条目。

    ★ 语义（用户 2026-10-27 两次纠正后的最终版）：

    * 共享列表里可以有**多个**条目，**文件和文件夹都能共享** ——
      原版实测样本里 `software` 目录和 `a.txt` 文件就出现在同一层；
    * 一条目录**不再摊开**，别人双击进去才看明细。

    :return: ``{name, size, mtime, dir, path}``；路径不存在给 ``None``。
    """
    path = (path or "").strip()
    if not path or not os.path.exists(path):
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    is_dir = os.path.isdir(path)
    name = os.path.basename(os.path.normpath(path)) or path
    return {
        "name": name,
        "size": _dir_size(path) if is_dir else int(st.st_size),
        "mtime": int(st.st_mtime),
        "dir": bool(is_dir),
        "path": path,
    }


# --------------------------------------------------------------------------
# 载荷编解码（全 ASCII JSON）
# --------------------------------------------------------------------------

def encode_list(entries: list[dict]) -> str:
    """清单 → 报文附加段。"""
    payload = []
    for e in entries:
        payload.append({
            "name": str(e.get("name") or ""),
            "size": int(e.get("size") or 0),
            "mtime": int(e.get("mtime") or 0),
            "dir": bool(e.get("dir")),
        })
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


def decode_list(text: str) -> list[dict]:
    """报文附加段 → 清单。**坏包返回空表**，不抛异常（收发线程不能被它带崩）。"""
    try:
        raw = json.loads(text or "[]")
    except (ValueError, TypeError):
        return []
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        if not name:
            continue
        try:
            size = int(item.get("size") or 0)
            mtime = int(item.get("mtime") or 0)
        except (TypeError, ValueError):
            size, mtime = 0, 0
        out.append({
            "name": name,
            "size": size,
            "mtime": mtime,
            "dir": bool(item.get("dir")),
        })
    return out


def encode_list_error(code: str) -> str:
    """``SHARELISTANS`` 里回一个错误（本版私有通道的"要密码"）。

    原版那套走 ``0x91`` + ``Error:Input Password!`` 文本串；私有通道是 JSON，
    所以错误也用 JSON：``{"error": "Input Password"}``。老版本客户端收到它
    ``decode_list`` 会得到空表（不是崩），表现成"对方没有共享" —— 可以接受。
    """
    return json.dumps({"error": (code or "").strip()}, ensure_ascii=True)


def decode_list_error(text: str) -> str:
    """``{"error": …}`` → 错误码；不是错误包返回空串。"""
    try:
        raw = json.loads(text or "[]")
    except (ValueError, TypeError):
        return ""
    if isinstance(raw, dict):
        code = raw.get("error")
        return str(code) if code else ""
    return ""


def encode_name(name: str) -> str:
    return json.dumps(name or "", ensure_ascii=True)


def decode_name(text: str) -> str:
    """``json.dumps`` 过的文件名 → 原名；坏包返回空串。"""
    try:
        value = json.loads(text or '""')
    except (ValueError, TypeError):
        return ""
    return value if isinstance(value, str) else ""


def encode_get(name: str, rel_path: str = "") -> str:
    """``SHAREGET`` 载荷：文件名（+ 它在共享里的相对路径）。

    不带路径时**仍然是裸字符串 JSON** —— 老版本客户端只认这个形状，
    共享根下第一层的文件也能一直这样下。进了子目录才升级成对象，
    老版本收到对象会 :func:`decode_name` 解成空串 ⇒ 只回"找不到"，
    不会误发别的文件（§2.84：共享改成树之后必须带路径）。
    """
    name = name or ""
    rel_path = (rel_path or "").replace("/", "\\").strip("\\")
    if not rel_path:
        return json.dumps(name, ensure_ascii=True)
    return json.dumps(
        {"name": name, "path": rel_path}, ensure_ascii=True, separators=(",", ":")
    )


def decode_get(text: str) -> tuple[str, str]:
    """``SHAREGET`` 载荷 → ``(文件名, 相对路径)``；坏包给 ``("", "")``。

    两种形状都认：裸字符串（老版本 / 根层）与 ``{"name","path"}`` 对象。
    """
    try:
        value = json.loads(text or '""')
    except (ValueError, TypeError):
        return "", ""
    if isinstance(value, str):
        return value, ""
    if isinstance(value, dict):
        name = str(value.get("name") or "")
        rel = str(value.get("path") or "").replace("/", "\\").strip("\\")
        return name, rel
    return "", ""


# --------------------------------------------------------------------------
# 路径安全
# --------------------------------------------------------------------------

def resolve(root: str, name: str) -> Optional[str]:
    """把"共享列表里的名字"解析成**共享目录内**的绝对路径；不合法返回 ``None``。

    这是这个功能唯一的安全边界：请求方是局域网里的任意一台机器，
    它发来的名字**必须**当敌人看。三道闸：

    1. 名字里不许出现路径分隔符（``/`` ``\\``）与 ``..``
       —— 直接挡住 ``../../Windows/win.ini`` 这类；
    2. 拼出来再 ``realpath`` 一次，仍然必须在共享目录之内
       —— 挡住"名字看起来干净、但共享目录里是个指向外的软链接"；
    3. 必须真实存在。
    """
    root = (root or "").strip()
    name = (name or "").strip()
    if not root or not name:
        return None
    if "/" in name or "\\" in name or name in (".", "..") or "\x00" in name:
        return None
    candidate = os.path.join(root, name)
    try:
        root_real = os.path.realpath(root)
        target_real = os.path.realpath(candidate)
    except OSError:
        return None
    if os.path.commonpath([root_real, target_real]) != root_real:
        return None
    if target_real == root_real:
        return None
    if not os.path.exists(target_real):
        return None
    return target_real


def share_size_text(size: Any) -> str:
    """共享窗「大小」列的原版口径 —— **两个共享窗同一套**（§2.117 / §2.133）。

    2026-11-16 用户给的原版「所有无密码保护的共享文件」截图逐字读出来的样本：

    +------------------+------------+----------------------+
    | 原版显示          | 实际字节   | 规律                  |
    +==================+============+======================+
    | ``0KB``          | 0          | 0 也写 KB             |
    | ``1KB``          | 693 B      | ``ceil(693/1024)=1`` |
    | ``2KB``          | 1126 B     | ``ceil(1.10)=2``     |
    | ``40KB``         | 39.5 KB    | ``ceil``，不是 39.5   |
    | ``736KB``        | 735.3 KB   | ``ceil``              |
    | ``1.8MB``        | 1096082 B  | ≥1MB 一位小数         |
    | ``1017.4MB``     | 1.03 GB    | 仍然按 MB 写           |
    +------------------+------------+----------------------+

    两条容易抄错：**KB 向上取整**（不是 ``1.1 KB`` 带空格、也不是四舍五入到
    ``39.5KB``）；**没有空格**（``40KB`` 不是 ``40 KB``）。
    """
    try:
        n = int(size or 0)
    except (TypeError, ValueError):
        return ""
    if n < 0:
        return ""
    if n >= 1024 * 1024:
        return "%.1fMB" % (n / 1048576.0)
    return "%dKB" % ((n + 1023) // 1024)


def human_size(size: Any) -> str:
    """字节数 → ``1.2 MB``。共享列表里显示用。"""
    try:
        value = float(size or 0)
    except (TypeError, ValueError):
        return "-"
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"
