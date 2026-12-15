"""``linx-harness`` 命令行入口：一次性子命令 + 无参进 REPL。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any, Optional

import click

from . import __version__
from .core import rpc
from .utils.repl_skin import ReplSkin

SKIN = ReplSkin("linx", version=__version__)

_CTX = {"json": False}


def _out(data: Any, human: Optional[str] = None) -> None:
    if _CTX["json"]:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        click.echo(human if human is not None else json.dumps(data, ensure_ascii=False))


def _call(cmd: str, **args: Any) -> Any:
    try:
        return rpc.call(cmd, **args)
    except rpc.RpcError as exc:
        if _CTX["json"]:
            click.echo(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            raise SystemExit(1)
        SKIN.error(str(exc))
        raise SystemExit(1) from exc


@click.group(invoke_without_command=True)
@click.option("--json", "as_json", is_flag=True, help="输出机器可读 JSON")
@click.pass_context
def cli(ctx: click.Context, as_json: bool) -> None:
    """邻讯 agent harness：驱动真实 LinX 后端做自动化测试。"""
    _CTX["json"] = as_json
    if ctx.invoked_subcommand is None:
        ctx.invoke(repl)


# ----------------------------------------------------------------------
# daemon
# ----------------------------------------------------------------------

@cli.group()
def daemon() -> None:
    """管理常驻后端（真实 Qt 应用进程）。"""


@daemon.command("start")
@click.option("--src", default=os.environ.get("LINX_SRC", ""), help="LinX 源码根目录")
@click.option("--home", default="", help="数据目录（默认临时目录）")
@click.option("--port", default=24250, type=int, help="IM 端口")
@click.option("--headless", "mode", flag_value="headless", help="offscreen，无真实窗口")
@click.option("--show", "mode", flag_value="show", default=True,
              help="显示主窗（光标测试必需，默认）")
def daemon_start(src: str, home: str, port: int, mode: str) -> None:
    info = rpc.read_session()
    if info:
        # 会话文件可能是上次崩溃留下的：先探活，探不通就当它已经死了
        try:
            rpc.call("ping", timeout=1.0)
            SKIN.warning(f"已有 daemon 在跑（pid {info.get('pid')}），先 stop 再起")
            return
        except Exception:                                  # noqa: BLE001
            rpc.clear_session()
    src = os.path.abspath(src or os.getcwd())
    args = [sys.executable, "-m", "cli_anything.linx.core.daemon",
            "--src", src, "--port", str(port)]
    if home:
        args += ["--home", os.path.abspath(home)]
    if mode == "headless":
        args.append("--headless")
    else:
        args.append("--show")
    kwargs: dict[str, Any] = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if os.name == "nt":
        kwargs["creationflags"] = 0x00000008 | 0x00000200   # DETACHED_PROCESS | NEW_PROCESS_GROUP
    subprocess.Popen(args, **kwargs)
    try:
        ready = rpc.wait_ready()
    except rpc.RpcError as exc:
        SKIN.error(str(exc))
        raise SystemExit(1) from exc
    _out(ready, f"daemon 已启动：pid {ready['pid']}，版本 {ready.get('version')}，"
                f"端口 {ready['port']}")


@daemon.command("stop")
def daemon_stop() -> None:
    try:
        rpc.call("shutdown", timeout=5)
    except rpc.RpcError:
        pass
    rpc.clear_session()
    _out({"stopped": True}, "daemon 已停止")


@daemon.command("status")
def daemon_status() -> None:
    info = rpc.read_session()
    if not info:
        _out({"running": False}, "没有运行中的 daemon")
        return
    _out(info, f"daemon 运行中：pid {info.get('pid')}，端口 {info['port']}，"
               f"模式 {'headless' if info.get('headless') else 'show'}")


# ----------------------------------------------------------------------
# 只读查询
# ----------------------------------------------------------------------

@cli.command()
def status() -> None:
    """应用状态：版本、端口、聊天窗、关键设置。"""
    data = _call("status")
    _out(data, f"版本 {data['version']}  端口 {data['port']}  "
               f"好友 {data['peers']}  聊天窗 {len(data['chat_windows'])}  "
               f"贴顶收起 {data['docked']}")


@cli.command()
def peers() -> None:
    """已发现的对端。"""
    rows = _call("peers")
    if _CTX["json"]:
        _out(rows)
        return
    if not rows:
        click.echo("（没有发现对端）")
        return
    SKIN.table(["IP", "昵称", "主机", "在线"],
               [[r["ip"], r["name"], r["host"], "是" if r["online"] else "否"] for r in rows])


@cli.command()
def windows() -> None:
    """当前打开的聊天窗。"""
    rows = _call("windows")
    if _CTX["json"]:
        _out(rows)
        return
    if not rows:
        click.echo("（没有聊天窗）")
        return
    SKIN.table(["对端", "标题", "可见", "位置"],
               [[r["ip"], r["title"], "是" if r["visible"] else "否",
                 f'{r["x"]},{r["y"]} {r["w"]}x{r["h"]}'] for r in rows])


# ----------------------------------------------------------------------
# 聊天窗
# ----------------------------------------------------------------------

@cli.group()
def chat() -> None:
    """聊天窗操作。"""


@chat.command("open")
@click.argument("ip")
def chat_open(ip: str) -> None:
    """打开（必要时创建）与某人的聊天窗。"""
    data = _call("chat_open", ip=ip)
    _out(data, f"已打开 {ip}：{data['title']}")


@chat.command("close")
@click.argument("ip")
def chat_close(ip: str) -> None:
    """关闭某人的聊天窗。"""
    data = _call("chat_close", ip=ip)
    _out(data, f"{ip} 聊天窗{'已关闭' if data['closed'] else '本来就不存在'}")


# ----------------------------------------------------------------------
# 报文注入（走生产解析路径）
# ----------------------------------------------------------------------

@cli.command()
@click.option("--command", "-c", required=True, help="命令号，支持 0x20 / 119")
@click.option("--ip", default="192.0.2.10", help="伪对端 IP")
@click.option("--user", default="Probe", help="伪对端用户名")
@click.option("--host", default="PROBE-PC", help="伪对端主机名")
@click.option("--extra", default="", help="附加段")
@click.option("--options", default=0, type=int, help="选项位（已左移）")
def inject(command: str, ip: str, user: str, host: str, extra: str, options: int) -> None:
    """注入一条任意 IPMSG 报文（命令号支持 0x72 / 114 两种写法）。"""
    data = _call("inject", command=int(str(command), 0), ip=ip, user=user, host=host,
                 extra=extra, options=options)
    _out(data, f"已注入命令 {data['command']}（{data['bytes']} 字节）来自 {data['ip']}")


@cli.command("message")
@click.option("--ip", default="192.0.2.10")
@click.option("--text", default="hello")
@click.option("--user", default="Probe")
@click.option("--host", default="PROBE-PC")
def send_message(ip: str, text: str, user: str, host: str) -> None:
    """模拟对端发来一条文本（SENDMSG 0x20）。"""
    data = _call("message", ip=ip, text=text, user=user, host=host)
    _out(data, f"已模拟 {user}@{ip} 发来：{text}")


@cli.command("open-you")
@click.option("--ip", default="192.0.2.10")
@click.option("--user", default="Probe")
@click.option("--host", default="PROBE-PC")
def open_you(ip: str, user: str, host: str) -> None:
    """模拟对端双击我们（OPEN_YOU 0x77）。"""
    data = _call("open_you", ip=ip, user=user, host=host)
    _out(data, f"已注入 OPEN_YOU 来自 {user}@{ip}")


@cli.command()
@click.option("--ip", required=True)
@click.option("--text", default="harness 测试消息")
def say(ip: str, text: str) -> None:
    """真的给对方发一条文本（会触发对方弹窗/提示）。"""
    data = _call("say", ip=ip, text=text)
    _out(data, f"已发送给 {ip}：{text}")


@cli.command()
@click.option("--ip", default="192.0.2.10")
def knock(ip: str) -> None:
    """模拟对端窗口抖动（KNOCK 0xD1）。"""
    data = _call("knock", ip=ip)
    _out(data, f"已注入抖动来自 {ip}")


# ----------------------------------------------------------------------
# 光标 / 停靠
# ----------------------------------------------------------------------

@cli.command()
@click.argument("x", type=int)
@click.argument("y", type=int)
@click.option("--settle-ms", default=120, help="移动后等待界面处理的时间")
def cursor(x: int, y: int, settle_ms: int) -> None:
    """把系统光标移到 (X, Y)，回报光标形状与命中控件。"""
    data = _call("cursor", x=x, y=y, settle_ms=settle_ms)
    _out(data, f"({data['x']},{data['y']}) 命中 {data['widget']}  "
               f"override={data['override']}")


@cli.command("cursor-state")
def cursor_state() -> None:
    """当前光标形状（不移动鼠标）。"""
    data = _call("cursor_state")
    _out(data, f"({data['x']},{data['y']}) 命中 {data['widget']}  "
               f"override={data['override']}")


@cli.group()
def dock() -> None:
    """贴顶收起相关。"""


@dock.command("state")
def dock_state() -> None:
    """当前停靠状态与窗口几何。"""
    data = _call("dock_state")
    _out(data, f"docked={data['docked']} y={data['y']} h={data['height']} "
               f"屏幕顶={data['screen_top']}")


@dock.command("apply")
@click.option("--on/--off", default=True, help="收起 / 展开")
def dock_apply(on: bool) -> None:
    """强制应用收起或展开。"""
    data = _call("dock_apply", docked=on)
    _out(data, f"docked={data['docked']} y={data['y']} h={data['height']}")


@dock.command("probe")
@click.argument("x", type=int)
@click.argument("y", type=int)
def dock_probe(x: int, y: int) -> None:
    """某坐标是否会触发展开。"""
    data = _call("dock_probe", x=x, y=y)
    _out(data, f"({x},{y}) {'命中' if data['hit'] else '未命中'}展开热区")


# ----------------------------------------------------------------------
# 日志 / 设置
# ----------------------------------------------------------------------

@cli.command("activate")
@click.argument("ip")
def activate(ip: str) -> None:
    """激活某会话的聊天窗（模拟用户点它）。"""
    data = _call("activate", ip=ip)
    _out(data, f"{ip} 聊天窗{'已激活' if data['active'] else '未成为活动窗口'}")


@cli.command("activate-main")
def activate_main() -> None:
    """把主窗拉到前台（让聊天窗变成非活动）。"""
    data = _call("activate_main")
    _out(data, "主窗" + ("已激活" if data["active_main"] else "未成为活动窗口"))


@cli.command("tray-double")
def tray_double() -> None:
    """模拟双击托盘图标。"""
    data = _call("tray_double")
    _out(data, f"主窗可见={data['main_visible']} 活动={data['main_active']} "
               f"收起={data['docked']} 闪烁={data['alerts'] or '（无）'}")


@cli.command("subnet")
@click.option("--add-range", multiple=True, help="追加 IP 或范围（如 192.168.2.1-192.168.2.254）")
@click.option("--remove-range", multiple=True, help="移除网段条目")
@click.option("--set-ranges", default=None, help="逗号分隔，整体替换网段列表")
@click.option("--ip-list", default=None, help="逗号分隔，整体替换指定 IP 列表")
@click.option("--batch/--no-batch", "batch_enabled", default=None, help="分批刷新开关")
@click.option("--batch-size", type=int, default=None, help="每批 IP 数")
@click.option("--interval", "batch_interval", type=float, default=None, help="批间隔秒数")
@click.option("--ip-list-enabled/--ip-list-disabled", default=None)
@click.option("--refresh", is_flag=True, help="立刻触发一次刷新/探测")
@click.option("--wait", type=float, default=0.0, help="返回前等待秒数（等扫描完成）")
def subnet(add_range, remove_range, set_ranges, ip_list, batch_enabled, batch_size,
           batch_interval, ip_list_enabled, refresh, wait) -> None:
    """网段好友IP设置：范围列表/指定 IP 列表/分批参数，并查看展开数量与扫描统计。"""
    args = {"add_range": list(add_range), "remove_range": list(remove_range),
            "refresh": bool(refresh), "wait": float(wait)}
    if set_ranges is not None:
        args["set_ranges"] = [x.strip() for x in set_ranges.split(",") if x.strip()]
    if ip_list is not None:
        args["ip_list"] = [x.strip() for x in ip_list.split(",") if x.strip()]
    if batch_enabled is not None:
        args["batch_enabled"] = bool(batch_enabled)
    if batch_size is not None:
        args["batch_size"] = int(batch_size)
    if batch_interval is not None:
        args["batch_interval"] = float(batch_interval)
    if ip_list_enabled is not None:
        args["ip_list_enabled"] = bool(ip_list_enabled)
    data = _call("subnet", **args)
    _out(
        data,
        f"网段 {len(data['ranges'])} 条 / IP 列表 {len(data['ip_list'])} 条 → 展开 {data['expanded']} 个地址"
        f"；分批={data['batch_enabled']}({data['batch_size']}/批, {data['batch_interval']}s)"
        f"；IP列表开关={data['ip_list_enabled']}；扫描统计={data['stats']}",
    )


@cli.command("alerts")
@click.option("--clear", is_flag=True, help="读取后清空")
def alerts(clear: bool) -> None:
    """正在闪烁提醒的会话与托盘状态。"""
    data = _call("alerts", clear=clear)
    _out(data, f"闪烁会话 {data['keys'] or '（无）'}；托盘闪烁={data['tray_blinking']}")


@cli.command("toasts")
@click.option("--clear", is_flag=True, help="读取后清空")
def toasts(clear: bool) -> None:
    """最近弹出的 Windows 通知（测试用）。"""
    rows = _call("toasts", clear=clear)
    if _CTX["json"]:
        _out(rows)
    elif not rows:
        click.echo("（没有通知）")
    else:
        SKIN.table(["标题", "内容"], [[r["title"], r["body"]] for r in rows])


@cli.command("log")
@click.option("-n", "lines", default=40, help="末尾多少行")
def log_tail(lines: int) -> None:
    """daemon 数据目录里的 linx.log 尾部。"""
    rows = _call("log_tail", n=lines)
    if _CTX["json"]:
        _out(rows)
    else:
        click.echo("\n".join(rows))


@cli.command("set")
@click.argument("key")
@click.argument("value")
def settings_set(key: str, value: str) -> None:
    """临时改一个设置项（如 auto_hide_dock true）。"""
    parsed: Any = value
    if value.lower() in ("true", "false"):
        parsed = value.lower() == "true"
    elif value.isdigit():
        parsed = int(value)
    data = _call("settings_set", **{key: parsed})
    _out(data, f"{key} = {parsed}")


# ----------------------------------------------------------------------
# REPL
# ----------------------------------------------------------------------

REPL_HELP = {
    "status": "应用状态",
    "peers": "对端列表",
    "windows": "聊天窗列表",
    "chat open <ip>": "打开聊天窗",
    "chat close <ip>": "关闭聊天窗",
    "message --ip <ip> --text <t>": "模拟收到文本",
    "open-you --ip <ip>": "模拟对端双击我们",
    "knock --ip <ip>": "模拟抖动",
    "cursor <x> <y>": "移动系统光标并回报",
    "dock state|apply|probe": "贴顶收起",
    "log -n 40": "日志尾部",
    "exit": "退出",
}


@cli.command()
def repl() -> None:
    """交互模式（无子命令时默认进入）。"""
    SKIN.print_banner()
    session = SKIN.create_prompt_session()
    while True:
        try:
            line = SKIN.get_input(session, project_name="linx")
        except (EOFError, KeyboardInterrupt):
            break
        line = (line or "").strip()
        if not line:
            continue
        if line in ("exit", "quit", "q"):
            break
        if line in ("help", "?"):
            SKIN.help(REPL_HELP)
            continue
        argv = line.split()
        try:
            cli.main(args=argv, standalone_mode=False)
        except SystemExit:
            pass
        except Exception as exc:                            # noqa: BLE001
            SKIN.error(str(exc))
    SKIN.print_goodbye()


def main() -> None:
    cli.main()


if __name__ == "__main__":
    main()
