"""E2E：启**真实**邻讯 daemon，用 CLI 驱动并验证行为。

这些用例不 mock 任何东西：daemon 里跑的是 LinxApp + MainWindow，报文注入走的是
生产代码的 ``LinxService._on_datagram``。跑法：

    python -m pytest cli_anything/linx/tests/test_full_e2e.py -v -s
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

SRC = os.environ.get(
    "LINX_SRC",
    os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")),
)
CLI = [sys.executable, "-m", "cli_anything.linx.linx_cli"]


def _run(*args: str, timeout: float = 120.0) -> subprocess.CompletedProcess:
    return subprocess.run(CLI + list(args), capture_output=True, text=True, timeout=timeout)


def _json(*args: str):
    out = _run("--json", *args)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.fixture(scope="module")
def daemon(tmp_path_factory):
    home = tmp_path_factory.mktemp("linx-home")
    out = _run("daemon", "start", "--src", SRC, "--home", str(home),
               "--headless", "--port", "24255")
    assert out.returncode == 0, out.stderr
    yield {"home": str(home)}
    _run("daemon", "stop")


def test_status_reports_real_app(daemon):
    data = _json("status")
    assert data["port"] == 24255
    assert data["version"]
    assert data["chat_windows"] == []


def test_inject_text_opens_chat_window(daemon):
    _run("message", "--ip", "192.0.2.10", "--text", "e2e-hello", "--user", "Probe")
    rows = _json("windows")
    assert any(r["ip"] == "192.0.2.10" for r in rows), rows


def test_open_you_does_not_create_window(daemon):
    """★ 1.10.3（harness 实测的根因修复）：没有会话时收到 0x77 **不许新建窗口**。

    飞秋会在"它自己开了与你的聊天窗"时发 0x77；照单新建就是用户看到的
    "莫名弹出一个好友的聊天窗"。原版只激活已有窗口。
    """
    _run("open-you", "--ip", "192.0.2.20", "--user", "双击者")
    rows = _json("windows")
    assert all(r["ip"] != "192.0.2.20" for r in rows), rows
    log = "\n".join(_json("log", "-n", "80"))
    assert "没有会话，按原版行为忽略" in log


def test_open_you_raises_existing_window(daemon):
    """已有窗口时，0x77 要把窗口提到前台（调用链可定位）。"""
    _run("chat", "open", "192.0.2.30")
    _run("open-you", "--ip", "192.0.2.30", "--user", "双击者")
    rows = _json("windows")
    assert any(r["ip"] == "192.0.2.30" for r in rows), rows
    log = "\n".join(_json("log", "-n", "40"))
    assert "_on_open_chat_requested" in log, "日志必须能定位调用链"


def test_getpubkey_is_answered(daemon):
    _run("inject", "-c", "0x72", "--ip", "192.0.2.30", "--user", "PubKeyReq")
    log = "\n".join(_json("log", "-n", "40"))
    assert "已回 0x73" in log


def test_dock_snaps_and_hit_is_limited(daemon):
    on = _json("dock", "apply", "--on")
    assert on["y"] == on["screen_top"], "收起后上沿必须贴住工作区顶"
    assert on["height"] == 3
    # 任务栏隐藏依赖真实窗口句柄：offscreen 下 winId 是假的，只校验几何
    if not _json("status")["headless"]:
        assert (on["is_tool"] or on["ex_tool"]), "收起成边条后不该占任务栏"
        assert on["visible"] is True, "改窗口标志后必须重新显示"
    off = _json("dock", "apply", "--off")
    assert off["y"] == off["screen_top"], "展开后也不许缩进屏幕上方"
    if not _json("status")["headless"]:
        assert not (off["is_tool"] or off["ex_tool"]), "展开后要回到任务栏"

    geo = off["geometry"]
    x, w = geo[0], geo[2]
    assert _json("dock", "probe", str(x + 10), "1")["hit"] is True
    # 右侧远处 / 顶部以下 —— 两者都不该触发展开
    assert _json("dock", "probe", str(x + w + 200), "1")["hit"] is False
    assert _json("dock", "probe", str(x + 10), "300")["hit"] is False


def test_unknown_rpc_command_surfaces_error():
    # 未知 CLI 子命令由 click 拦下（非 0 退出）
    out = _run("definitely-not-a-command")
    assert out.returncode != 0

def test_no_system_toast_when_chat_window_open(daemon):
    """★ 1.10.4：聊天窗开着时**不弹系统通知**（Windows/Linux 同一条出口）。

    先在没有窗口时收消息 → 应该有通知；再开着窗口收消息 → 不该有。
    """
    _run("toasts", "--clear")

    _run("message", "--ip", "192.0.2.50", "--text", "窗口没开：应该有通知")
    got = _json("toasts", "--clear")
    assert got, "窗口没开时应当弹系统通知"

    _run("chat", "open", "192.0.2.50")
    _run("message", "--ip", "192.0.2.50", "--text", "窗口开着：不该再弹")
    assert _json("toasts", "--clear") == [], "聊天窗开着时不该弹系统通知"

def test_tray_double_click_opens_alert_chat(daemon):
    """★ 1.10.4：托盘在闪时，双击托盘 → 打开并激活对应聊天窗。"""
    _run("chat", "open", "192.0.2.95")
    _run("activate-main")
    _run("message", "--ip", "192.0.2.95", "--text", "双击托盘跳过来")
    alerts = _json("alerts")
    assert "192.0.2.95" in alerts["keys"], alerts
    # headless 没有系统托盘，只校验"有会话在等提醒"
    if alerts["tray_present"]:
        assert alerts["tray_blinking"] is True

    chat_title = next(r["title"] for r in _json("windows") if r["ip"] == "192.0.2.95")
    out = _json("tray-double")
    assert out["alerts"] == [], "双击后该会话的提醒应清除"
    assert out["active_title"] == chat_title, out


def test_tray_double_click_restores_docked_main(daemon):
    """★ 1.10.4：贴顶收起后双击托盘 → 主界面展开，且不会立刻又收回去。"""
    _run("alerts", "--clear")          # 先清掉别的用例留下的提醒
    _run("dock", "apply", "--on")
    assert _json("dock", "state")["docked"] is True
    _run("tray-double")
    state = _json("dock", "state")
    assert state["docked"] is False, "双击托盘应展开主界面"
    assert state["height"] > 3



def test_subnet_settings_expand_and_persist(daemon):
    """★ 1.10.15：网段好友IP设置——范围展开、指定 IP 列表、落盘、非法输入报错。"""
    data = _json(
        "subnet",
        "--set-ranges", "127.0.0.1-127.0.0.2,10.9.9.9",
        "--ip-list", "127.0.0.1:24299",
        "--ip-list-enabled",
        "--no-batch",
    )
    assert data["ranges"] == ["127.0.0.1-127.0.0.2", "10.9.9.9"], data
    assert data["ip_list"] == ["127.0.0.1:24299"]
    assert data["expanded"] == 4, data            # 2 + 1 + 1
    assert data["ip_list_enabled"] is True

    again = _json("subnet")
    assert again["ranges"] == ["127.0.0.1-127.0.0.2", "10.9.9.9"]
    assert again["ip_list"] == ["127.0.0.1:24299"]

    added = _json("subnet", "--add-range", "172.16.0.5")
    assert "172.16.0.5" in added["ranges"]
    removed = _json("subnet", "--remove-range", "172.16.0.5")
    assert "172.16.0.5" not in removed["ranges"]

    bad = _run("subnet", "--add-range", "not-an-ip")
    assert bad.returncode != 0
    assert "合法的 IP" in (bad.stderr + bad.stdout)


def test_subnet_refresh_sends_unicast_probes(daemon):
    """★ 1.10.15：刷新时真的把上线报文**单播**到网段/IP 列表里的地址。

    在 127.0.0.1 上开一个 UDP 监听当"其他网段的某个人"，配进指定 IP 列表（带端口），
    触发刷新 → 监听口应收到 IPMSG 的 BR_ENTRY（命令低字节 1）。
    """
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.settimeout(0.3)
    try:
        before = _json("subnet")["stats"]["cycles"]
        data = _json(
            "subnet",
            "--set-ranges", "127.0.0.2-127.0.0.3",
            "--ip-list", f"127.0.0.1:{port}",
            "--ip-list-enabled",
            "--no-batch",
            "--refresh",
            "--wait", "0.6",
        )
        assert data["expanded"] == 3, data
        stats = data["stats"]
        assert stats["cycles"] > before, stats
        assert stats["last_targets"] == 3, stats
        assert stats["last_batches"] == 1, stats     # 关分批 → 一次发完
        assert stats["last_sent"] == 3, stats

        packets = []
        while not packets:
            try:
                buf, _addr = sock.recvfrom(65535)
            except socket.timeout:
                break
            packets.append(buf)
        assert packets, "刷新后没有收到任何网段探测包"
        first = packets[0]
        # 报文形如 ``1_lbt6_0#...#9:<msgno>:<name>:<host>:<cmd>:...``，cmd 低字节 1 = BR_ENTRY
        assert first.startswith(b"1_lbt6_0#"), first[:80]
        fields = first.split(b"\x00", 1)[0].split(b":")
        assert len(fields) >= 5, first[:120]
        command = int(fields[4])
        assert command & 0xFF == 1, f"cmd={command} 不是 BR_ENTRY"
    finally:
        sock.close()


def test_subnet_batching_interval(daemon):
    """★ 1.10.15：开启「分批次」后，每批 N 个、按间隔发（5 个地址/每批 2 个 = 3 批）。"""
    data = _json(
        "subnet",
        "--set-ranges", "127.0.0.1-127.0.0.5",
        "--ip-list", "",
        "--ip-list-disabled",
        "--batch", "--batch-size", "2", "--interval", "0.4",
        "--refresh",
        "--wait", "1.6",
    )
    assert data["batch_enabled"] is True
    assert data["batch_size"] == 2
    assert data["expanded"] == 5
    stats = data["stats"]
    assert stats["last_targets"] == 5, stats
    assert stats["last_batches"] == 3, stats        # 5 个 / 每批 2 个 = 3 批
    assert stats["last_sent"] == 5, stats
    # 两段 0.4s 间隔 → 整轮明显超过一次发完（给 0.5s 余量防止调度抖动误判）
    assert stats["last_ms"] >= 500, stats
