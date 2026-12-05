"""本地系统提示要进历史记录（README §2.79）。

**用户原话**（贴了一串聊天区提示之后）：

    ⓘ haha 给您发送了 1 个文件(夹),请在右侧接收.时间 19:42:48.
    ⓘ 已开始接收 … → C:/Users/…/Desktop
    ⓘ 文件 … 接收完成， 保存路径： “…” 。
    打⁠开⁠文⁠件  打⁠开⁠所⁠在⁠文⁠件⁠夹  删⁠除  永⁠久⁠删⁠除
    ⓘ 文件全部接收完成。 总共大小: … 平均速度: … 费时: … 共1个文件:…
    ⓘ 已永久删除 …。
    => `类似这样的提示信息也要作为历史记录保存下来可查`

§2.70 当年把这些提示定成"只在聊天区留痕、不进历史"（原版也是即时富文本），
现在按用户要求推翻：它们以 ``kind=SYSTEM`` 的消息落库，重开聊天窗能原样还原，
「查看聊天记录」里查得到、导得出。

钉住四件事：

1. 落库/读回不丢字段：``kind`` 仍是 SYSTEM，``note``（保存路径）原样回来；
2. 聊天区回放**不许**多一行"haha 19:42:48"的消息头（它不是消息，是提示）；
3. 接收完成那条要能凭 ``text``（文件名）+ ``note``（路径）拼回原句；
4. 记录窗与导出文本里都能看见，并且带时间。
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from linx.model.message import Direction, Message, MessageKind  # noqa: E402
from linx.model.notice import receive_done_text  # noqa: E402
from linx.store.history import History, export_messages_to_text  # noqa: E402
from linx.ui import message_view as mv  # noqa: E402
from linx.ui.chat_window import ChatWindow  # noqa: E402
from linx.ui.history_viewer import HistoryViewer  # noqa: E402
from linx.ui.message_view import MessageView  # noqa: E402
from linx.ui.theme import get_palette  # noqa: E402

PEER = "172.26.125.239"
DAY = time.mktime(time.strptime("2026-10-26 19:42:48", "%Y-%m-%d %H:%M:%S"))


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


class _TmpHistory(unittest.TestCase):
    """每个用例一个临时库（绝不碰真实聊天记录）。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.history = History(os.path.join(self.tmp.name, "linx.db"))
        self.addCleanup(self.history.close)


class TestNoteRoundTrip(_TmpHistory):
    def test_plain_notice_survives(self) -> None:
        self.history.add_message(
            Message(
                peer_ip=PEER,
                peer_name="haha",
                kind=MessageKind.SYSTEM,
                text="已开始接收 讲话.pdf → C:/Users/abc/Desktop",
                timestamp=DAY,
            )
        )
        rows = self.history.recent_messages(PEER)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].kind, MessageKind.SYSTEM)
        self.assertIn("已开始接收", rows[0].text)
        self.assertEqual(rows[0].note, "")

    def test_receive_done_keeps_name_and_path(self) -> None:
        path = r"C:\Users\PC\Desktop\讲话.pdf"
        self.history.add_message(
            Message(
                peer_ip=PEER,
                peer_name="haha",
                kind=MessageKind.SYSTEM,
                text="讲话.pdf",
                note=path,
                timestamp=DAY,
            )
        )
        msg = self.history.recent_messages(PEER)[0]
        self.assertEqual(msg.text, "讲话.pdf")
        self.assertEqual(msg.note, path)
        # 拼回去必须跟当初聊天区那一行**一字不差**
        self.assertEqual(
            receive_done_text(msg.text, msg.note),
            f"文件 讲话.pdf 接收完成， 保存路径： “{path}” 。",
        )

    def test_old_database_gets_note_column(self) -> None:
        """老库（没有 note 列）要能自动补列，不能报错。"""
        import sqlite3

        db = os.path.join(self.tmp.name, "old.db")
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE messages (uid TEXT PRIMARY KEY, peer_ip TEXT NOT NULL,"
            " direction TEXT NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL,"
            " body TEXT NOT NULL DEFAULT '', packet_no INTEGER NOT NULL DEFAULT 0,"
            " peer_name TEXT NOT NULL DEFAULT '', peer_host TEXT NOT NULL DEFAULT '',"
            " attachments TEXT NOT NULL DEFAULT '', font_family TEXT NOT NULL DEFAULT '',"
            " font_size INTEGER NOT NULL DEFAULT 0, font_color TEXT NOT NULL DEFAULT '',"
            " rich TEXT NOT NULL DEFAULT '', ts REAL NOT NULL)"
        )
        conn.execute(
            "INSERT INTO messages(uid, peer_ip, direction, kind, state, body, ts)"
            " VALUES('a', ?, 'in', 'text', 'acked', '老消息', ?)",
            (PEER, DAY),
        )
        conn.commit()
        conn.close()

        hist = History(db)
        try:
            cols = {
                r[1]
                for r in hist._conn.execute("PRAGMA table_info(messages)")  # noqa: SLF001
            }
            self.assertIn("note", cols, "老库要补上 note 列")
            self.assertEqual(hist.recent_messages(PEER)[0].note, "")
        finally:
            hist.close()


class TestChatWindowPersists(_TmpHistory):
    """``ChatWindow`` 侧的两个落库出口（不必真开窗口，给它一个替身 self）。"""

    class _Stub:
        peer_ip = PEER

        def __init__(self, history) -> None:
            self.history = history
            self.app = type("A", (), {"engine": type("E", (), {"history": history})()})()
            self.message_view = type(
                "V", (), {"texts": [], "append_system": lambda s, t, kind="notice": s.texts.append(t)}
            )()

        def _peer_name(self) -> str:
            return "haha"

    _Stub._remember_note = ChatWindow._remember_note  # type: ignore[attr-defined]

    def test_append_notice_writes_a_record(self) -> None:
        stub = self._Stub(self.history)
        ChatWindow.append_notice(stub, "已拒收对方发来的文件。")
        self.assertEqual(stub.message_view.texts, ["已拒收对方发来的文件。"])
        rows = self.history.recent_messages(PEER)
        self.assertEqual([r.kind for r in rows], [MessageKind.SYSTEM])
        self.assertEqual(rows[0].text, "已拒收对方发来的文件。")

    def test_delete_notice_writes_a_record(self) -> None:
        stub = self._Stub(self.history)
        ChatWindow._remember_note(stub, "已永久删除 讲话.pdf。")
        rows = self.history.recent_messages(PEER)
        self.assertEqual(rows[-1].text, "已永久删除 讲话.pdf。")

    def test_save_history_off_means_no_record(self) -> None:
        """系统设置里关掉「保存聊天记录」⇒ 提示也不许偷偷落库。"""
        self.history.record_enabled = False
        stub = self._Stub(self.history)
        ChatWindow.append_notice(stub, "已开始接收 a.pdf → D:/x")
        self.assertEqual(self.history.recent_messages(PEER), [])


class TestMessageViewReplay(unittest.TestCase):
    def setUp(self) -> None:
        _qapp()
        self.view = MessageView(get_palette("fluent"), self_name="我")
        self.addCleanup(self.view.deleteLater)

    def _lines(self) -> list[str]:
        return [ln for ln in self.view.toPlainText().splitlines() if ln.strip()]

    def test_note_has_no_message_head(self) -> None:
        """提示不是消息：回放时**不许**加 "haha 19:42:48" 那行头。"""
        self.view.append_message(
            Message(
                peer_ip=PEER,
                kind=MessageKind.SYSTEM,
                text="已开始接收 讲话.pdf → C:/tmp",
                timestamp=DAY,
            ),
            "haha",
        )
        lines = self._lines()
        self.assertIn("— 2026-10-26 —", lines)
        self.assertTrue(lines[1].startswith("ⓘ 已开始接收"), lines[1])
        self.assertNotIn("haha", self.view.toPlainText())

    def test_receive_done_replay_restores_text_and_links(self) -> None:
        path = os.path.join(tempfile.gettempdir(), "讲话.pdf")
        self.view.append_message(
            Message(
                peer_ip=PEER,
                kind=MessageKind.SYSTEM,
                text="讲话.pdf",
                note=path,
                timestamp=DAY,
            ),
            "haha",
        )
        # 链接文字里塞了 U+2060（防换行用的词连接符），比较前先剔掉
        text = self.view.toPlainText().replace("\u2060", "")
        self.assertIn(receive_done_text("讲话.pdf", path), text)
        # 四个操作链接要一起回来，否则"可查"就只剩半句话
        for label in ("打开文件", "打开所在文件夹", "删除", "永久删除"):
            self.assertIn(label, text)

    def test_same_note_twice_is_deduped(self) -> None:
        msg = Message(
            peer_ip=PEER, kind=MessageKind.SYSTEM, text="已拒收对方发来的文件。",
            timestamp=DAY,
        )
        self.view.append_message(msg, "haha")
        self.view.append_message(msg, "haha")
        self.assertEqual(self.view.toPlainText().count("已拒收"), 1)

    def test_delete_action_asks_upper_layer_to_persist(self) -> None:
        """「永久删除」成功后的那行提示要发信号让 ChatWindow 落库。"""
        got: list[str] = []
        self.view.notePersistRequested.connect(got.append)
        target = os.path.join(tempfile.gettempdir(), "待删的.pdf")
        with open(target, "wb") as fh:
            fh.write(b"x")
        try:
            orig_delete, orig_confirm = mv.delete_forever, self.view._confirm_delete
            mv.delete_forever = lambda p: (True, "")
            self.view._confirm_delete = lambda p: True  # type: ignore[assignment]
            try:
                self.view._run_file_action("purge", target)
            finally:
                mv.delete_forever, self.view._confirm_delete = orig_delete, orig_confirm
        finally:
            if os.path.exists(target):
                os.remove(target)
        self.assertEqual(got, ["已永久删除 待删的.pdf。"])


class TestVisibleInHistory(_TmpHistory):
    """「查看聊天记录」与导出都要看得见。"""

    def _add_note(self) -> None:
        self.history.add_message(
            Message(
                peer_ip=PEER, peer_name="haha", kind=MessageKind.SYSTEM,
                text="已开始接收 讲话.pdf → C:/tmp", timestamp=DAY,
            )
        )
        self.history.add_message(
            Message(
                peer_ip=PEER, peer_name="haha", kind=MessageKind.SYSTEM,
                text="讲话.pdf", note=r"C:\Users\PC\Desktop\讲话.pdf", timestamp=DAY + 1,
            )
        )

    def test_history_viewer_shows_notes(self) -> None:
        _qapp()
        self._add_note()

        class _App:
            def __init__(self, history) -> None:
                self.engine = type("E", (), {"history": history})()

            def peer(self, ip):
                return None

        viewer = HistoryViewer(_App(self.history), PEER, palette=get_palette("fluent"))
        self.addCleanup(viewer.deleteLater)
        text = viewer.browser.toPlainText()
        self.assertIn("ⓘ 已开始接收 讲话.pdf → C:/tmp", text)
        self.assertIn(receive_done_text("讲话.pdf", r"C:\Users\PC\Desktop\讲话.pdf"), text)
        # 带上时间才算"可查"（一屏提示总得能排先后）
        self.assertIn("19:42:48", text)

    def test_export_contains_notes(self) -> None:
        self._add_note()
        text = export_messages_to_text(self.history.recent_messages(PEER), "haha")
        self.assertIn("ⓘ 已开始接收 讲话.pdf → C:/tmp", text)
        self.assertIn("接收完成", text)
        # 系统提示没有"发送者"，不该写成 "haha: ⓘ …"
        self.assertNotIn("haha: ⓘ 已开始接收", text)


if __name__ == "__main__":
    unittest.main()
