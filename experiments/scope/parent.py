"""模拟旧实例：拉起新实例后立刻退出。mode=plain|scope"""
import os, subprocess, sys

mode, logf = sys.argv[1], sys.argv[2]
child = os.path.join(os.path.dirname(os.path.abspath(__file__)), "child.py")
if mode == "plain":
    cmd = [sys.executable, child, logf]
else:
    cmd = ["systemd-run", "--user", "--scope", "--quiet", sys.executable, child, logf]
import time as _t
with open(logf, "a", encoding="utf-8") as fh:
    fh.write("PARENT mode=%s spawned, 等 2 秒（模拟握手）后退出\n" % mode)
errf = open(logf + ".err", "ab")
subprocess.Popen(cmd, start_new_session=True,
                 stdout=errf, stderr=errf)
_t.sleep(2.0)
with open(logf, "a", encoding="utf-8") as fh:
    fh.write("PARENT exiting\n")
sys.exit(0)
