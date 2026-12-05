"""端口绑定失败的"人话"诊断。

**Windows 上 ``bind()`` 失败有两种完全不同的原因，错误码能分开，处理办法也
完全相反** —— 混着说会把人带偏：用户看到"端口被占用"就去关飞秋，关完还是起不来。

  ==========  ====================================  ============================
  错误码       真实含义                               该做什么
  ==========  ====================================  ============================
  10048       地址已被占用（真有人占着）              结束那个进程 / 换端口
  10013       权限被拒 —— 绝大多数时候**不是**        看是不是落在系统「排除端口
              "被占用"，而是端口落在 Windows 的        段」里（hns + winnat 会把
              **保留（排除）端口段**里                 动态端口范围切走几段）
  ==========  ====================================  ============================

实测（Windows 11，本机）：

  >>> 2425 在排除段 2380-2479 内
  errno=13  winerror=10013  [WinError 10013] 以一种访问权限不允许的方式…
  >>> 已被本进程监听
  errno=10048 winerror=10048 [WinError 10048] 通常每个套接字地址…

所以判断顺序必须是**先看 10013 → 查排除段**，再谈"被占用"。
"""

from __future__ import annotations

import subprocess
import sys

__all__ = [
    "describe_bind_failure",
    "dynamic_range",
    "excluded_ranges",
    "reserved_range_for",
]

_WIN = sys.platform.startswith("win")
#: windowed 版（打包后无控制台）跑 netsh 不要让黑框闪一下
_CREATE_NO_WINDOW = 0x08000000


def _netsh(*args: str) -> str:
    """跑一条 ``netsh int ipv4 <args>``，按**控制台代码页**解码。

    中文系统上 netsh 输出是 GBK，硬解 UTF-8 会变乱码（然后区间一个都解析不出来，
    诊断静默降级成"未知原因"—— 这正是最坏的情况）。
    """
    if not _WIN:
        return ""
    try:
        done = subprocess.run(  # noqa: S603 - 参数是常量，没有 shell
            ["netsh", "int", "ipv4", *args],
            capture_output=True,
            timeout=5,
            check=False,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    raw = done.stdout or b""
    for enc in ("mbcs", "gbk", "utf-8"):
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", "replace")


def excluded_ranges(proto: str = "tcp", runner=None) -> list[tuple[int, int]]:
    """取系统「排除端口段」（``netsh int ipv4 show excludedportrange``）。

    中英文输出都能解析：数据行就是 ``  2380   2479  `` 或带一个 ``*`` 标记，
    表头/脚注里的词不是纯数字，自然被过滤掉。
    """
    text = (runner or _netsh)("show", "excludedportrange", f"protocol={proto}")
    out: list[tuple[int, int]] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        lo, hi = int(parts[0]), int(parts[1])
        if 0 < lo <= hi <= 65535:
            out.append((lo, hi))
    return out


def dynamic_range(proto: str = "tcp", runner=None) -> tuple[int, int] | None:
    """取动态端口范围，返回 ``(起, 止)``；拿不到返回 None。

    Windows 默认 TCP/UDP 都是 49152 起 16384 个。**被改成 1024 起**的机器上，
    Hyper-V / WSL 会在低段切走保留段，于是 2425 这种"标准端口"反而绑不上。
    """
    text = (runner or _netsh)("show", "dynamicport", proto)
    nums: list[int] = []
    for line in text.splitlines():
        head, sep, tail = line.replace("：", ":").partition(":")
        if not sep:
            continue
        tail = tail.strip()
        if tail.isdigit():
            nums.append(int(tail))
    if len(nums) < 2 or nums[1] <= 0:
        return None
    return nums[0], nums[0] + nums[1] - 1


def reserved_range_for(
    port: int, proto: str = "tcp", runner=None
) -> tuple[int, int] | None:
    """端口若落在某个排除段里，返回那一段，否则 None。"""
    for lo, hi in excluded_ranges(proto, runner=runner):
        if lo <= port <= hi:
            return lo, hi
    return None


def describe_bind_failure(
    exc: BaseException,
    port: int,
    *,
    proto: str = "tcp",
    app_name: str = "",
    runner=None,
) -> str:
    """把 ``bind()`` 抛出的 OSError 翻译成能照着做的提示。"""
    name = app_name or "程序"
    winerror = getattr(exc, "winerror", None)
    code = winerror if winerror else getattr(exc, "errno", None)
    first = f"{name} 无法监听端口 {port}：{exc}"

    # ---- 10013：权限被拒 —— 先查"是不是落在保留段"，别急着说被占用 ----
    if code == 10013:
        rng = reserved_range_for(port, proto, runner=runner)
        if rng is not None:
            span = dynamic_range(proto, runner=runner)
            lines = [
                first,
                "",
                f"原因：这个端口并没有被别的程序占用 —— 它落在 Windows 的"
                f"「保留（排除）端口段 {rng[0]}-{rng[1]}」里，系统直接拒绝绑定"
                "（错误码 10013）。",
                "这种段通常是 Hyper-V / WSL / 容器平台（hns + winnat 服务）从"
                "“动态端口范围”里切走的，跟本程序没关系。",
            ]
            if span is not None:
                lines.append(
                    f"本机 {proto.upper()} 动态端口范围现在是 {span[0]}-{span[1]}；"
                    "Windows 默认是 49152-65535。"
                )
            lines += [
                "",
                "三条出路（按推荐顺序）：",
                "  1) 把动态范围恢复默认，然后重启（推荐，治本）：",
                f"       netsh int ipv4 set dynamicport {proto} start=49152 num=16384",
                "  2) 只想临时放开（WSL2 / Docker 会断网，用完再开回来）：",
                "       管理员执行  net stop winnat   →   net start winnat",
                "  3) 换个端口：在「基本设置」里改成别的端口（双方都要改）。",
            ]
            return "\n".join(lines)
        return "\n".join(
            [
                first,
                "",
                "原因：系统拒绝了绑定请求（错误码 10013），但它不在当前的排除"
                "端口段里 —— 多半是别的套接字用 SO_EXCLUSIVEADDRUSE 独占了这个"
                "端口（某些 VPN / 抓包 / 安全软件会这么干）。",
                "重启电脑后重试，或在「基本设置」里换个端口。",
            ]
        )

    # ---- 10048：真的被占用 ----
    if code == 10048:
        return "\n".join(
            [
                first,
                "",
                "原因：这个端口已经被别的程序占用（本机还开着另一个同类客户端，"
                f"或另一个 {name}）。",
                f"查是谁：netstat -ano | findstr :{port}   再到任务管理器结束对应 PID；",
                "或者在「基本设置」里换一个端口（双方要改成一样的）。",
            ]
        )

    # ---- POSIX：1000 以下要特权 ----
    if code == 13:
        return "\n".join(
            [
                first,
                "",
                f"原因：当前用户没有绑定 {port} 端口的权限（Linux/macOS 上小于 1024"
                " 的端口需要 root 或 CAP_NET_BIND_SERVICE）。",
                "用 sudo 运行，或在「基本设置」里改用 1024 以上的端口。",
            ]
        )

    return "\n".join(
        [
            first,
            "常见原因：本机已运行另一个同类客户端，或端口被其他程序占用。",
            "请在「基本设置」里改用其它端口。",
        ]
    )
