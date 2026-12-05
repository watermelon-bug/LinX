"""「要接收的文件」列表**不许**混进已经收完的旧文件（2026-10-26 用户报的 bug）。

**用户原话**：`收完文件后，再次收到文件时，前面已经接收过的文件会再次出现在
要接收的文件列表中。`

根因：``TransferPanel._collect_rows()`` 里是 **`if` + `if/else`**（第二个 `if`
独立，不是 `elif`）。紧凑接收面板收完 offers 之后，`else` 分支照样执行，把
**该会话所有 IN 传输任务——包括 DONE 的**——也拼进了表格。面板因为"还有邀约"
重新可见时，`refresh()` 就把那些已完成的老任务一起画出来。

现在的规则：紧凑接收面板 = 待决策邀约 + **正在传**的任务（PENDING/ACTIVE）；
收完/失败/取消的一律不列（它们的信息在消息区那行「文件 X 接收完成， 保存路径：…」）。

全部离屏；app 用只提供 ``all_transfers()`` / ``peer()`` 的假对象。
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from linx.model.message import (  # noqa: E402
    Attachment,
    Direction,
    PendingOffer,
    TransferState,
    TransferTask,
)
from linx.ui.theme import get_palette  # noqa: E402
from linx.ui.transfer_panel import TransferPanel  # noqa: E402

PEER = "172.26.125.239"


class _FakeApp:
    def __init__(self) -> None:
        self.tasks: list[TransferTask] = []

    def all_transfers(self):
        return list(self.tasks)

    def peer(self, ip):
        return None

    def cancel_transfer(self, uid):        # 面板按钮里会连上来，不点用不到
        return None

    def resend_transfer(self, uid):
        return None

    def add(self, name: str, state: TransferState) -> TransferTask:
        task = TransferTask(
            peer_ip=PEER,
            attachment=Attachment(file_id=1, name=name, size=100),
            direction=Direction.IN,
            state=state,
            started_at=1.0,
            finished_at=2.0 if state == TransferState.DONE else 0.0,
            local_path=os.path.join(os.sep, "tmp", name),
        )
        self.tasks.append(task)
        return task


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


class TestReceivePanelRows(unittest.TestCase):
    def setUp(self) -> None:
        _qapp()
        self.app = _FakeApp()
        self.panel = TransferPanel(
            self.app,
            palette=get_palette("fluent"),
            peer_ip=PEER,
            direction=Direction.IN,
            compact=True,
        )
        self.addCleanup(self.panel.deleteLater)

    def _names(self) -> list[str]:
        return [self.panel.table.item(r, 0).text() for r in range(self.panel.item_row_count)]

    def _offer(self, name: str) -> PendingOffer:
        offer = PendingOffer(
            peer_ip=PEER,
            attachments=[Attachment(file_id=7, name=name, size=1024)],
            packet_no=4242,
        )
        self.panel.add_offer(offer)
        return offer

    # ---- 核心：收完的不许再出现 ----

    def test_a_finished_receive_leaves_no_row(self) -> None:
        self.app.add("旧文件.pdf", TransferState.DONE)
        self.panel.refresh()
        self.assertEqual(self.panel.item_row_count, 0, "收完的任务不许占着待接收列表")

    def test_old_finished_files_do_not_come_back_with_a_new_offer(self) -> None:
        """用户报的那一幕：收完 A，再收到 B，列表里只有 B。"""
        self.app.add("旧文件.pdf", TransferState.DONE)
        self.app.add("更早的文件.zip", TransferState.DONE)
        self._offer("新文件.txt")
        self.assertEqual(self._names(), ["新文件.txt"])

    def test_failed_and_cancelled_are_hidden_too(self) -> None:
        self.app.add("传失败.pdf", TransferState.FAILED)
        self.app.add("被取消.pdf", TransferState.CANCELLED)
        self.panel.refresh()
        self.assertEqual(self.panel.item_row_count, 0)

    # ---- 正在传的还要看得见（那是进度，不是历史）----

    def test_active_download_is_still_listed(self) -> None:
        self.app.add("正在传.bin", TransferState.ACTIVE)
        self.panel.refresh()
        self.assertEqual(self._names(), ["正在传.bin"])

    def test_pending_download_is_still_listed(self) -> None:
        self.app.add("排队中.bin", TransferState.PENDING)
        self.panel.refresh()
        self.assertEqual(self._names(), ["排队中.bin"])

    def test_offer_rows_come_first_then_active(self) -> None:
        self.app.add("正在传.bin", TransferState.ACTIVE)
        self._offer("待接收.txt")
        self.assertEqual(self._names(), ["待接收.txt", "正在传.bin"])

    # ---- 收完一个、再来一个：整条链路 ----

    def test_accepting_then_receiving_again_shows_only_the_new_file(self) -> None:
        self._offer("第一个.pdf")
        offer = self.panel.offers[0]
        # 模拟「点接收」：附件摘走 → 邀约出列 → 任务变成 DONE
        self.app.add("第一个.pdf", TransferState.ACTIVE)
        offer.attachments.clear()
        self.panel.remove_offer(offer)
        self.panel.refresh()
        self.assertEqual(self._names(), ["第一个.pdf"], "下载中要看得见")

        self.app.tasks[0].state = TransferState.DONE
        self._offer("第二个.pdf")
        self.assertEqual(self._names(), ["第二个.pdf"], "收完的那条必须消失")


if __name__ == "__main__":
    unittest.main()
