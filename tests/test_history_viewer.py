"""「查看聊天记录」窗口（README §2.74）。

用户要求**样式与功能严格对齐原版**：左边一张「用户名/主机/登录名」用户表、
右边记录区、"首页/上页/下页/尾页 + 当前第 N/M 页 + 到第 [ ] 页"分页、
两个勾选项（按用户标识合并显示 / 不显示图片内容）、以及
"删除日志 / 刷新 / 修复日志文件 / 整理图像文件 / 导出 / 导入 / 查找内容"那一排。

这里钉住三件事：

  * **结构** —— 列标题、按钮文案与顺序、分页控件齐全（原版就是这么一排）；
  * **分页** —— 一页 = 一天（原版一天一个 log 文件，所以它的"页"天然按天）；
  * **功能** —— 选中用户 → 只出他的记录；取消勾选图片 → 不再插图片；
    删除日志真的删；导出再导入能回到原样。

全部离屏；不需要引擎/网络（拿一个只带 ``history`` 的假 app）。
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from linx.model.message import Attachment, Direction, Message, MessageKind  # noqa: E402
from linx.store.history import History  # noqa: E402
from linx.ui.history_viewer import HistoryViewer  # noqa: E402
from linx.ui.theme import get_palette  # noqa: E402

PEER = "172.26.125.239"
OTHER = "172.26.112.1"


class _FakeEngine:
    def __init__(self, history: History) -> None:
        self.history = history

    def _backfill_image_path(self, msg) -> None:  # 只在「整理图像文件」里用到
        return None


class _FakeApp:
    def __init__(self, history: History) -> None:
        self.engine = _FakeEngine(history)

    def peer(self, ip):  # noqa: D401 - 记录窗只需要显示名
        return None


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


class TestHistoryViewer(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def setUp(self) -> None:
        _qapp()
        self.db = tempfile.TemporaryDirectory(dir=self.tmp.name)
        self.addCleanup(self.db.cleanup)
        self.history = History(os.path.join(self.db.name, "linx.db"))
        self.app = _FakeApp(self.history)
        self.palette = get_palette("fluent")

        # 两天各两条 + 一条带图的
        day1 = time.mktime(time.strptime("2026-10-24 10:00:00", "%Y-%m-%d %H:%M:%S"))
        day2 = time.mktime(time.strptime("2026-10-25 21:41:26", "%Y-%m-%d %H:%M:%S"))
        self.history.add_message(
            Message(peer_ip=PEER, peer_name="haha", text="第一天的消息",
                    direction=Direction.IN, timestamp=day1)
        )
        self.history.add_message(
            Message(peer_ip=PEER, peer_name="haha", text="第一天的回复",
                    direction=Direction.OUT, timestamp=day1 + 60)
        )
        self.image_path = os.path.join(self.db.name, "shot.png")
        image = QImage(40, 30, QImage.Format_RGB32)
        image.fill(0xFF3366FF)
        image.save(self.image_path, "PNG")
        self.history.add_message(
            Message(peer_ip=PEER, peer_name="haha", kind=MessageKind.IMAGE,
                    direction=Direction.IN, timestamp=day2,
                    attachments=[Attachment(file_id=1, name="截图.png",
                                            local_path=self.image_path, size=10)])
        )
        self.history.add_message(
            Message(peer_ip=OTHER, peer_name="PC", text="别人家的记录",
                    direction=Direction.IN, timestamp=day2 + 30)
        )

    def tearDown(self) -> None:
        self.history.close()

    def _open(self, peer=PEER) -> HistoryViewer:
        viewer = HistoryViewer(self.app, peer, palette=self.palette)
        self.addCleanup(viewer.deleteLater)
        return viewer

    # ---- 结构 ----

    def test_title_and_columns_match_the_original(self) -> None:
        viewer = self._open()
        self.assertEqual(viewer.windowTitle(), "查看聊天记录")
        headers = [
            viewer.user_table.horizontalHeaderItem(i).text()
            for i in range(viewer.user_table.columnCount())
        ]
        self.assertEqual(headers, ["用户名", "主机", "登录名"])

    def test_button_row_order_matches_the_original(self) -> None:
        from PySide6.QtWidgets import QPushButton

        viewer = self._open()
        labels = [b.text() for b in viewer.findChildren(QPushButton)]
        for expected in ("删除日志", "刷新", "修复日志文件", "整理图像文件",
                         "导出", "导入", "查找", "关闭"):
            self.assertIn(expected, labels, f"缺少原版那颗「{expected}」")
        # 顺序：删除日志 在 刷新 之前，修复/整理 在 导出 之前
        order = [lab for lab in labels if lab in
                 ("删除日志", "刷新", "修复日志文件", "整理图像文件", "导出", "导入")]
        self.assertEqual(order, ["删除日志", "刷新", "修复日志文件",
                                 "整理图像文件", "导出", "导入"])

    def test_two_checkboxes_match_the_original_wording(self) -> None:
        viewer = self._open()
        self.assertEqual(viewer.merge_check.text(), "上面列表中以用户标识(MAC)进行合并显示")
        self.assertTrue(viewer.merge_check.isChecked(), "原版默认勾上")
        self.assertEqual(viewer.hide_images.text(), "不显示图片内容,可提高显示速度,减少内存")
        self.assertFalse(viewer.hide_images.isChecked())

    def test_user_table_lists_only_peers_with_records(self) -> None:
        viewer = self._open()
        names = [
            viewer.user_table.item(row, 0).text()
            for row in range(viewer.user_table.rowCount())
        ]
        self.assertEqual(sorted(names), sorted(["haha", "PC"]))
        # 打开时指定的对端要被选中，记录区就是他的
        self.assertIn(PEER, viewer._row_ips)  # noqa: SLF001
        viewer.page_first()
        self.assertIn("第一天的消息", viewer.browser.toPlainText())

    # ---- 分页（一页 = 一天）----

    def test_one_page_per_day(self) -> None:
        viewer = self._open()
        self.assertEqual(viewer._days, ["2026-10-24", "2026-10-25"])  # noqa: SLF001
        # 打开就落在最后一页（§2.81），不能还停在 1/2
        self.assertEqual(viewer.page_label.text(), "当前第 2/2 页")
        viewer.page_first()
        self.assertEqual(viewer.page_label.text(), "当前第 1/2 页")
        self.assertIn("第一天的消息", viewer.browser.toPlainText())
        self.assertIn("第一天的回复", viewer.browser.toPlainText())

    def test_opens_on_the_last_page(self) -> None:
        """用户要求："查看历史聊天记录应该默认定位到最后一页"（§2.81）。

        原先是 ``self._page = 1``，每次打开都停在一个月前那天，要连点
        「尾 页」才看得到最近的对话。
        """
        viewer = self._open()
        self.assertEqual(viewer._page, len(viewer._days))  # noqa: SLF001
        self.assertEqual(viewer.page_spin.value(), len(viewer._days))
        # 切左边另一个用户，同样落到他那批记录的最后一页
        other = next(
            row for row in range(viewer.user_table.rowCount())
            if PEER not in (viewer.user_table.item(row, 0).data(Qt.UserRole) or [])
        )
        viewer.user_table.selectRow(other)
        self.assertIn("PC", viewer.user_table.item(other, 0).text())
        self.assertEqual(viewer._page, len(viewer._days))  # noqa: SLF001
        # 点「刷新」也回到最新的那天，而不是留在历史页
        viewer.page_first()
        viewer.reload()
        self.assertEqual(viewer._page, len(viewer._days))  # noqa: SLF001

    def test_page_spin_edit_field_is_wide_enough(self) -> None:
        """§2.80：全局 QSS + 两个子按钮会把编辑区压成 15px，数字整块看不见。

        判据取**编辑区宽度**而不是"数颜色"—— 旧写法渲染出来的像素颜色有
        32 种（那 1px 里还残留字的边缘），颜色数区分不出来（§2.50 同款）。
        """
        from PySide6.QtTest import QTest

        from linx.ui.theme import DEFAULT_SKIN, ThemeState

        app = QApplication.instance()
        app.setStyleSheet(
            ThemeState(palette=get_palette(DEFAULT_SKIN), font_family="Tahoma",
                       font_size=9).qss()
        )
        self.addCleanup(app.setStyleSheet, "")
        viewer = self._open()
        viewer.show()
        QTest.qWait(60)
        try:
            edit = viewer.page_spin.lineEdit()
            # 实测（这几种环境写死在这里，免得后人以为阈值是拍脑袋定的）：
            #   真实 windows 平台  旧写法 11px / 修好后 52px（= 框宽）
            #   offscreen          旧写法 38px / 修好后 52px
            # 所以判据取"编辑区≈框宽"，两种环境都能把旧写法判出来。
            self.assertGreaterEqual(
                edit.width(), viewer.page_spin.width() - 6,
                f"分页数字框编辑区只有 {edit.width()}px（框 "
                f"{viewer.page_spin.width()}px）—— 数字看不见（§2.81）",
            )
            self.assertIn(
                "::up-button", viewer.page_spin.styleSheet(),
                "要用控件作用域的 QSS 压掉上下箭头，别动 buttonSymbols（§2.50）",
            )
        finally:
            viewer.close()

    def test_record_area_shows_date_header(self) -> None:
        """§2.78：记录跨日了要能看出是哪天 ⇒ 每页顶上写明日期。

        原版一天一个 log 文件，所以它不写日期；我们只有"一页一天"的分页，
        用户原话"历史聊天记录跨日了要显示日期"，这里钉住日期头。
        """
        viewer = self._open()
        viewer.page_first()
        lines = [ln for ln in viewer.browser.toPlainText().splitlines() if ln.strip()]
        self.assertEqual(lines[0], "2026-10-24", f"第一行应是日期头：{lines[:2]}")
        self.assertTrue(lines[1].startswith("haha 10:00:00"), lines[1])

    def test_date_header_follows_page(self) -> None:
        """翻到哪页，日期头就是哪天 —— 不能一直是某一页的日期。"""
        viewer = self._open()
        # 打开默认在最后一页，日期头就是最后那天
        lines = [ln for ln in viewer.browser.toPlainText().splitlines() if ln.strip()]
        self.assertEqual(lines[0], "2026-10-25", f"打开时日期头不对：{lines[:2]}")
        viewer.page_first()
        lines = [ln for ln in viewer.browser.toPlainText().splitlines() if ln.strip()]
        self.assertEqual(lines[0], "2026-10-24", f"翻到第一页后日期头不对：{lines[:2]}")

    def test_pager_buttons_walk_pages(self) -> None:
        viewer = self._open()
        viewer.page_next()
        self.assertEqual(viewer.page_label.text(), "当前第 2/2 页")
        self.assertIn("21:41:26", viewer.browser.toPlainText())
        self.assertNotIn("第一天的消息", viewer.browser.toPlainText())

        viewer.page_first()
        self.assertEqual(viewer._page, 1)  # noqa: SLF001
        viewer.page_last()
        self.assertEqual(viewer._page, 2)  # noqa: SLF001
        viewer.page_prev()
        self.assertEqual(viewer._page, 1)  # noqa: SLF001

    def test_page_spinbox_jumps(self) -> None:
        viewer = self._open()
        self.assertEqual((viewer.page_spin.minimum(), viewer.page_spin.maximum()), (1, 2))
        viewer.page_spin.setValue(2)
        self.assertEqual(viewer._page, 2)  # noqa: SLF001

    def test_first_and_last_buttons_are_disabled_at_the_edges(self) -> None:
        viewer = self._open()
        # 打开在最后一页 ⇒ 下页/尾页 灰掉
        self.assertTrue(viewer._first_btn.isEnabled())
        self.assertTrue(viewer._prev_btn.isEnabled())
        self.assertFalse(viewer._next_btn.isEnabled())
        self.assertFalse(viewer._last_btn.isEnabled())
        viewer.page_first()
        self.assertFalse(viewer._first_btn.isEnabled())
        self.assertFalse(viewer._prev_btn.isEnabled())
        self.assertTrue(viewer._next_btn.isEnabled())
        self.assertTrue(viewer._last_btn.isEnabled())

    # ---- 记录区 ----

    def test_message_header_is_name_then_time(self) -> None:
        viewer = self._open()
        viewer.page_first()  # 打开默认在最后一页（§2.81），这里要看第一天那两条
        text = viewer.browser.toPlainText()
        self.assertIn("haha 10:00:00", text)
        self.assertIn("我 10:01:00", text, "自己发的显示「我」")

    def test_hiding_images_removes_the_picture_block(self) -> None:
        viewer = self._open()
        viewer.page_next()
        self.assertGreater(
            viewer.browser.document().resource.__self__.idealWidth(), 0
        )  # 文档可用即说明渲染没炸
        blocks_with_image = self._count_image_blocks(viewer)
        self.assertEqual(blocks_with_image, 1, "默认要把图显示出来")

        viewer.hide_images.setChecked(True)
        self.assertEqual(self._count_image_blocks(viewer), 0, "勾上后不许再插图片")
        self.assertIn("[文件] 截图.png", viewer.browser.toPlainText())

    @staticmethod
    def _count_image_blocks(viewer: HistoryViewer) -> int:
        from PySide6.QtGui import QTextCursor

        count = 0
        doc = viewer.browser.document()
        block = doc.begin()
        while block.isValid():
            it = block.begin()
            while not it.atEnd():
                frag = it.fragment()
                if frag.isValid() and frag.charFormat().isImageFormat():
                    count += 1
                it += 1
            block = block.next()
        return count

    # ---- 查找 ----

    def test_find_jumps_to_the_page_containing_the_keyword(self) -> None:
        viewer = self._open()
        viewer.find_edit.setText("第一天的消息")
        with patch("linx.ui.history_viewer.QMessageBox.information"):
            viewer.find_next()
        self.assertEqual(viewer._page, 1)  # noqa: SLF001
        self.assertTrue(viewer.browser.textCursor().hasSelection())

    def test_find_reports_when_nothing_matches(self) -> None:
        viewer = self._open()
        viewer.find_edit.setText("根本没有这句")
        with patch("linx.ui.history_viewer.QMessageBox.information") as info:
            viewer.find_next()
        self.assertTrue(info.called)

    # ---- 删除 / 导出 / 导入 ----

    def test_delete_log_removes_only_the_selected_peer(self) -> None:
        viewer = self._open()
        with patch(
            "linx.ui.history_viewer.QMessageBox.question",
            return_value=QMessageBox.Yes,
        ), patch("linx.ui.history_viewer.QMessageBox.information"):
            viewer.delete_log()
        self.assertEqual(self.history.recent_messages(PEER), [])
        self.assertEqual(len(self.history.recent_messages(OTHER)), 1, "别人的不许动")

    def test_delete_log_does_nothing_when_declined(self) -> None:
        viewer = self._open()
        with patch(
            "linx.ui.history_viewer.QMessageBox.question",
            return_value=QMessageBox.No,
        ):
            viewer.delete_log()
        self.assertEqual(len(self.history.recent_messages(PEER)), 3)

    def test_export_then_import_round_trip(self) -> None:
        viewer = self._open()
        out = os.path.join(self.db.name, "导出.txt")
        with patch(
            "linx.ui.history_viewer.QFileDialog.getSaveFileName",
            return_value=(out, "文本文件 (*.txt)"),
        ), patch("linx.ui.history_viewer.QMessageBox.information"):
            viewer.export()
        self.assertTrue(os.path.isfile(out))

        # 清空再导入，条数与正文都要回来
        self.history.clear_history(PEER)
        viewer.reload()
        with patch(
            "linx.ui.history_viewer.QFileDialog.getOpenFileName",
            return_value=(out, "文本文件 (*.txt)"),
        ), patch("linx.ui.history_viewer.QMessageBox.information"):
            viewer.import_log()
        rows = self.history.recent_messages(PEER)
        self.assertEqual(len(rows), 3)
        self.assertTrue(any("第一天的消息" in m.text for m in rows))

    def test_repair_log_reports_integrity_ok(self) -> None:
        viewer = self._open()
        with patch("linx.ui.history_viewer.QMessageBox.information") as info:
            viewer.repair_log()
        self.assertTrue(info.called)
        self.assertIn("ok", info.call_args[0][2].lower())
