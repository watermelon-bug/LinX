"""重启时"新 scope"包装的单元测试（1.10.10）。

背景：Linux 上旧实例退出会触发 systemd 回收它的 cgroup，给组内所有进程发
SIGTERM；``start_new_session`` 只换会话不换 cgroup，所以新实例被一起带走。
修法是用 ``systemd-run --user --scope`` 先建新 cgroup。

★ 1.10.9 的教训：包装函数写好了，但 ``cmd`` 在包装**之前**就构造完了，
  真正执行的还是原始命令 —— 真机日志照样是 systemd 发 SIGTERM。这两条用例
  就是防止这种"改了却没接上"的回归。
"""

from __future__ import annotations

import unittest

from linx.ui import main_window as mw


class TestRestartScope(unittest.TestCase):
    def test_wraps_with_systemd_run_when_probe_ok(self) -> None:
        origin_platform, origin_which = mw.sys.platform, mw.shutil.which
        origin_ready, origin_env = mw._systemd_scope_ready, dict(mw.os.environ)
        try:
            mw.sys.platform = "linux"
            mw.shutil.which = lambda name: "/usr/bin/systemd-run"      # noqa: ARG005
            mw._systemd_scope_ready = lambda runner: True               # noqa: ARG005
            mw.os.environ["XDG_RUNTIME_DIR"] = "/run/user/1000"
            mw.os.environ["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/run/user/1000/bus"
            prog, args = mw._spawn_in_new_scope("/opt/LinX/LinX", ["--wait-port", "8"])
        finally:
            mw.sys.platform, mw.shutil.which = origin_platform, origin_which
            mw._systemd_scope_ready = origin_ready
            mw.os.environ.clear()
            mw.os.environ.update(origin_env)

        self.assertTrue(prog.endswith("systemd-run"), prog)
        self.assertEqual(args[:3], ["--user", "--scope", "--quiet"])
        self.assertEqual(args[3:], ["/opt/LinX/LinX", "--wait-port", "8"])

    def test_falls_back_when_probe_fails(self) -> None:
        origin_platform, origin_which = mw.sys.platform, mw.shutil.which
        origin_ready = mw._systemd_scope_ready
        try:
            mw.sys.platform = "linux"
            mw.shutil.which = lambda name: "/usr/bin/systemd-run"      # noqa: ARG005
            mw._systemd_scope_ready = lambda runner: False              # noqa: ARG005
            prog, args = mw._spawn_in_new_scope("/opt/LinX/LinX", ["--port", "2425"])
        finally:
            mw.sys.platform, mw.shutil.which = origin_platform, origin_which
            mw._systemd_scope_ready = origin_ready

        self.assertEqual(prog, "/opt/LinX/LinX")
        self.assertEqual(args, ["--port", "2425"])


if __name__ == "__main__":
    unittest.main()
