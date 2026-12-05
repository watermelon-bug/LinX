"""消息区里点附件链接**不许**把聊天记录换掉（2026-10-26 用户报的 bug）。

**用户原话**：`接收文件完成后，点击打开文件，或者打开文件所在目录等链接，
会清空当前聊天窗口全部消息。`

根因：``MessageView`` 继承 ``QTextBrowser``，而 ``openLinks`` **默认是 True** ——
点 ``file://`` 链接时浏览器会自己 ``setSource()`` 把**整个文档换成那个文件的内容**
（.xlsx 是一屏乱码、不认识的类型就是空白）。我们当时只关了
``setOpenExternalLinks``（那只管"要不要交给系统浏览器"），所以一点就"清空"。

实测（修复前）：
    点链接 → reveal() 被调用 **且** toPlainText() 从 '聊天记录第一行\\n报表.xlsx'
    变成 'xxxxxxxxxx'（文件内容）。

这里钉住：``openLinks() is False``，且**真点一下**（QTest 打鼠标事件）之后
文档一字不变、原来的消息都还在。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, Qt, QUrl  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from linx.ui import message_view as mv  # noqa: E402
from linx.ui.message_view import MessageView, action_href  # noqa: E402
from linx.ui.theme import get_palette  # noqa: E402


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


class TestAttachmentLinksDoNotReplaceTheDocument(unittest.TestCase):
    def setUp(self) -> None:
        _qapp()
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.file = os.path.join(self.tmp.name, "报表.xlsx")
        with open(self.file, "wb") as fh:
            fh.write(b"x" * 10)   # 不是文本：一旦被当文档加载，内容就是一串 x

        self.revealed: list[str] = []
        self._orig_reveal = mv.reveal_in_file_manager
        mv.reveal_in_file_manager = self.revealed.append
        self.addCleanup(self._restore)

        self.view = MessageView(get_palette("fluent"))
        self.view.resize(600, 400)
        self.view.show()          # 得先 show，块几何才算得出来（否则 cursorRect 是 1px）
        _qapp().processEvents()

    def _restore(self) -> None:
        mv.reveal_in_file_manager = self._orig_reveal

    def _load(self, html: str) -> None:
        self.view.setHtml(html)
        _qapp().processEvents()

    def _click_last_block(self) -> None:
        """点最后一段的**文字区域内侧**（块几何 + 20px 缩进处）。"""
        doc = self.view.document()
        rect = doc.documentLayout().blockBoundingRect(doc.lastBlock())
        point = QPoint(
            int(rect.left()) + 20,
            int(rect.top()) + int(rect.height() / 2) - self.view.verticalScrollBar().value(),
        )
        QTest.mouseClick(self.view.viewport(), Qt.LeftButton, Qt.NoModifier, point)
        _qapp().processEvents()

    # ---- 根本原因 ----

    def test_open_links_is_disabled(self) -> None:
        """`openLinks` 默认 True —— 必须显式关掉，否则点了就跳转换文档。"""
        self.assertFalse(self.view.openLinks())
        self.assertFalse(self.view.openExternalLinks())

    # ---- 附件名（file:// 链接）----

    def test_clicking_a_file_link_keeps_every_message(self) -> None:
        self._load(
            "<p>第一行聊天记录</p>"
            "<p>第二行聊天记录</p>"
            f'<p><a href="{QUrl.fromLocalFile(self.file).toString()}">报表.xlsx</a></p>'
        )
        before = self.view.toPlainText()
        self.assertIn("第一行聊天记录", before)

        self._click_last_block()

        self.assertEqual(len(self.revealed), 1, "点附件名要在文件管理器里定位到它")
        # QUrl.toLocalFile() 回的是正斜杠（C:/…），Windows API 两种都吃，这里只比路径
        self.assertEqual(os.path.abspath(self.revealed[0]), os.path.abspath(self.file))
        self.assertEqual(
            self.view.toPlainText(), before, "点链接后聊天记录被换掉了（openLinks 又开了？）"
        )

    # ---- 「接收完成」那行的四个 linxact:// 链接 ----

    def test_clicking_open_file_link_keeps_every_message(self) -> None:
        self._load(
            "<p>前面的聊天记录</p>"
            f'<p><a href="{action_href("open", self.file)}">打开文件</a></p>'
        )
        before = self.view.toPlainText()
        self._click_last_block()
        self.assertEqual(self.view.toPlainText(), before)

    def test_clicking_reveal_link_keeps_every_message(self) -> None:
        self._load(
            "<p>前面的聊天记录</p>"
            f'<p><a href="{action_href("reveal", self.file)}">打开文件所在文件夹</a></p>'
        )
        before = self.view.toPlainText()
        self._click_last_block()
        self.assertEqual(len(self.revealed), 1)
        self.assertEqual(os.path.abspath(self.revealed[0]), os.path.abspath(self.file))
        self.assertEqual(self.view.toPlainText(), before)

    def test_missing_file_still_only_warns(self) -> None:
        """文件已经不在了：只写一行警告，不许换文档、也不用去调资源管理器。"""
        gone = os.path.join(self.tmp.name, "早就删了.pdf")
        self._load(
            f'<p><a href="{action_href("open", gone)}">打开文件</a></p>'
        )
        self._click_last_block()
        self.assertEqual(self.revealed, [], "文件不在就别去开资源管理器")
        self.assertIn("文件已经不在了", self.view.toPlainText())


if __name__ == "__main__":
    unittest.main()
