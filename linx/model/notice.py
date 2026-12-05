"""本地系统提示的**文案**（原版逐字，含标点细节）。

放在 model 层是因为它被两边同时需要：

* ``ui/message_view.py`` —— 渲染聊天区那几行；
* ``store/history.py`` —— 导出聊天记录时要按同样格式还原一句话。

如果留在 ui 层，store 就得反过来 import ui（分层会乱），文案也会各写一份
然后慢慢写歪。**这里只做字符串拼接，不碰 Qt、不碰数据库。**
"""

from __future__ import annotations


def size_no_space(n: int | float) -> str:
    """``1.0MB`` 这种**不带空格**的写法（原版接收完成提示就是这个格式）。

    注意别拿 ``Attachment.human_size()`` 来顶替 —— 那个产出 ``1.0 MB``（带空格），
    用在附件行上是对的，但原版这两句提示里确实没有空格。
    """
    value = float(max(n, 0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}TB"


def receive_done_text(name: str, path: str) -> str:
    """单个文件接收完成那行。

    原版逐字：``文件 讲话.pdf 接收完成， 保存路径： “c:\\…\\讲话.pdf” 。``

    标点照抄 —— 全角逗号 + **空格**、全角冒号 + **空格**、**中文弯引号**、
    右引号后还有一个空格才到全角句号。看着别扭也别改。
    """
    return f"文件 {name} 接收完成， 保存路径： “{path}” 。"


def receive_all_text(tasks: list) -> str:
    """全部接收完成那行。

    原版逐字：``文件全部接收完成。 总共大小: 1.0MB 平均速度:65.3MB/s
    费时:0.01秒 共1个文件:讲话.pdf``

    ★ 空格是**不统一**的：``总共大小: `` 冒号后有空格，后面
    ``平均速度:`` / ``费时:`` / ``共N个文件:`` 都**没有** —— 原版就这样。
    """
    done = [t for t in tasks if getattr(t, "local_path", "")]
    if not done:
        done = list(tasks)
    total = sum(max(int(getattr(t.attachment, "size", 0) or 0), 0) for t in done)
    starts = [t.started_at for t in done if getattr(t, "started_at", 0)]
    ends = [t.finished_at for t in done if getattr(t, "finished_at", 0)]
    # 费时按**墙钟**（最早开始 → 最晚结束）算，跟原版那种"1MB 用了 0.01 秒、
    # 于是速度 65MB/s"的口径一致；逐文件累加会把并行传输算重。
    span = (max(ends) - min(starts)) if starts and ends else 0.0
    if span <= 0.005:  # 无耗时信息 / 快得量不出来：原版最小显示 0.01 秒
        span = 0.01
    bps = total / span if span > 0 else 0.0
    names = ",".join(t.attachment.name for t in done)
    return (
        f"文件全部接收完成。 总共大小: {size_no_space(total)} "
        f"平均速度:{size_no_space(int(bps))}/s "
        f"费时:{span:.2f}秒 共{len(done)}个文件:{names}"
    )


__all__ = ["size_no_space", "receive_done_text", "receive_all_text"]
