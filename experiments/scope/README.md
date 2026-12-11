# systemd cgroup 连带清理 —— 最小复现与验证

真机现象：Linux 上「重启应用」→ 新实例起来 100ms 后消失。
1.10.8 的发送方监视线程点名：`pid=1477[systemd] cmd=/usr/lib/systemd/systemd --user`。

机制：旧实例以 systemd 单元（service/scope）运行，单元停止时 systemd 回收它的
cgroup 并给组内所有进程发 SIGTERM。`start_new_session` 只换会话、不换 cgroup，
所以新实例仍留在将死的 cgroup 里。

## 复现（WSL 或任意 systemd 桌面）

```bash
# A 旧方式：普通 spawn
systemd-run --user --unit=exp-a --collect --working-directory=$PWD \
    python3 $PWD/parent.py plain /tmp/expA.log
sleep 14; cat /tmp/expA.log

# B 新方式：systemd-run --user --scope
systemd-run --user --unit=exp-b --collect --working-directory=$PWD \
    python3 $PWD/parent.py scope /tmp/expB.log
sleep 14; cat /tmp/expB.log
```

实测结果：

```
A: START cgroup=.../exp-a.service   →  SIGNAL 15 sender=<pid>[systemd]  →  进程被带走
B: START cgroup=.../run-xxx.scope   →  （无任何信号）                   →  SURVIVED
```

`child.py` 用 `pthread_sigmask` + `sigwaitinfo` 记录信号与发送方；
`parent.py` 拉起子进程后等 2 秒（模拟握手）再退出，与真实重启流程一致。
