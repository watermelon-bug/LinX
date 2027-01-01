"""存储层测试：SQLite 聊天记录 + JSON 配置。

这些测试用临时目录，不碰用户真实数据。重点验证：

  * 联系人 upsert（同一 IP 改名后要更新而不是插重复行）
  * 消息按会话与时间正确排序、关键词搜索
  * 分组改名要连带更新成员的分组字段（原版这一步很容易留下孤儿分组）
  * 备份/还原是一致性快照（用 SQLite 原生 backup API）
  * 配置里的未知字段要能安全忽略（升级/降级都不该崩）
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.model.message import Direction, Message, MessageKind, MessageState  # noqa: E402
from linx.model.peer import Peer  # noqa: E402
from linx.protocol.attachment import Attachment  # noqa: E402
from linx.store.config import Settings, SettingsManager  # noqa: E402
from linx.store.history import History, export_messages_to_text  # noqa: E402


class TestHistory(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.history = History(self.db_path)
        self.addCleanup(self.history.close)

    # ---- 联系人 ----

    def test_peer_upsert_updates_in_place(self) -> None:
        self.history.save_peer(Peer(ip="10.0.0.5", name="旧名字", host="pc1"))
        self.history.save_peer(Peer(ip="10.0.0.5", name="新名字", host="pc1"))

        peers = self.history.load_peers()
        self.assertEqual(len(peers), 1, "同一 IP 应更新而不是插入重复行")
        self.assertEqual(peers[0].name, "新名字")

    def test_peer_note_and_delete(self) -> None:
        self.history.save_peer(Peer(ip="10.0.0.6", name="张三"))
        self.history.set_note("10.0.0.6", "财务-张")
        peers = self.history.load_peers()
        self.assertEqual(peers[0].note, "财务-张")

        self.history.delete_peer("10.0.0.6")
        self.assertEqual(self.history.load_peers(), [])

    def test_peer_locked_roundtrip(self) -> None:
        self.history.save_peer(Peer(ip="10.0.0.7", name="李四", locked=True))
        peers = self.history.load_peers()
        self.assertTrue(peers[0].locked)

    # ---- 分组 ----

    def test_group_rename_updates_members(self) -> None:
        self.history.ensure_group("研发部")
        self.history.save_peer(Peer(ip="10.0.0.8", name="王五", group="研发部"))
        self.history.rename_group("研发部", "技术部")

        peers = self.history.load_peers()
        self.assertEqual(peers[0].group, "技术部", "分组改名后成员应跟着走")
        names = [n for n, _ in self.history.list_groups()]
        self.assertIn("技术部", names)
        self.assertNotIn("研发部", names)

    def test_delete_group_returns_members_to_default(self) -> None:
        self.history.ensure_group("临时组")
        self.history.save_peer(Peer(ip="10.0.0.9", name="赵六", group="临时组"))
        self.history.delete_group("临时组")

        peers = self.history.load_peers()
        self.assertEqual(peers[0].group, "我的好友", "删组不该把好友一起删掉")

    # ---- 消息 ----

    def test_messages_ordered_and_limited(self) -> None:
        for i in range(10):
            self.history.add_message(
                Message(peer_ip="10.0.0.5", text=f"第 {i} 条", timestamp=1000 + i)
            )
        rows = self.history.recent_messages("10.0.0.5", limit=5)
        self.assertEqual(len(rows), 5)
        # 最近的 5 条，且按时间升序返回（方便直接渲染）
        self.assertEqual([m.text for m in rows], [f"第 {i} 条" for i in range(5, 10)])
        self.assertEqual([m.timestamp for m in rows], sorted(m.timestamp for m in rows))

    def test_messages_isolated_per_peer(self) -> None:
        self.history.add_message(Message(peer_ip="a", text="给A"))
        self.history.add_message(Message(peer_ip="b", text="给B"))
        self.assertEqual([m.text for m in self.history.recent_messages("a")], ["给A"])
        self.assertEqual([m.text for m in self.history.recent_messages("b")], ["给B"])

    def test_search_messages(self) -> None:
        self.history.add_message(Message(peer_ip="a", text="明天开会记得带材料"))
        self.history.add_message(Message(peer_ip="a", text="午饭吃什么"))
        self.history.add_message(Message(peer_ip="b", text="开会地点改到三楼"))

        hits = self.history.search_messages("开会")
        self.assertEqual(len(hits), 2)

        only_a = self.history.search_messages("开会", peer_ip="a")
        self.assertEqual(len(only_a), 1)
        self.assertEqual(only_a[0].peer_ip, "a")

    def test_search_escapes_like_wildcards(self) -> None:
        self.history.add_message(Message(peer_ip="a", text="进度 100%"))
        self.history.add_message(Message(peer_ip="a", text="进度 1000"))
        self.history.add_message(Message(peer_ip="a", text="a_b"))
        self.history.add_message(Message(peer_ip="a", text="axb"))
        self.assertEqual(
            [m.text for m in self.history.search_messages("100%")], ["进度 100%"]
        )
        self.assertEqual(
            [m.text for m in self.history.search_messages("a_b")], ["a_b"]
        )

    def test_message_state_update(self) -> None:
        msg = Message(peer_ip="a", text="hi", direction=Direction.OUT,
                      state=MessageState.SENT)
        self.history.add_message(msg)
        self.history.update_message_state(msg.uid, MessageState.ACKED)

        rows = self.history.recent_messages("a")
        self.assertEqual(rows[0].state, MessageState.ACKED)

    def test_attachment_roundtrip(self) -> None:
        atts = [
            Attachment(file_id=0x10, name="报表.xlsx", size=4096),
            Attachment(file_id=0x11, name="图片.png", size=2048),
        ]
        msg = Message(peer_ip="a", text="附件", attachments=atts,
                      kind=MessageKind.FILE)
        self.history.add_message(msg)

        rows = self.history.recent_messages("a")
        self.assertEqual(len(rows[0].attachments), 2)
        self.assertEqual(rows[0].attachments[0].name, "报表.xlsx")
        self.assertEqual(rows[0].attachments[0].size, 4096)

    def test_attachment_local_path_and_dir_type_survive_reload(self) -> None:
        """★ §2.71：附件必须连 **local_path 和 file_type** 一起存。

        1.5.9 及以前只存 ``file_id/name/size``。于是内嵌图片关掉聊天窗再打开时
        本地路径没了 ⇒ ``inline_image_path()`` 返回空 ⇒ 图片退化成附件行，
        正文里那串占位标记 ``/~#>tid<B~`` 赤裸裸显示出来
        （用户实测 Windows / Linux 都中）。文件夹也会退化成普通文件。
        """
        from linx.protocol.attachment import FileType

        img = os.path.join(self.tmp.name, "截图-20261025-211336.jpg")
        atts = [
            Attachment(file_id=0, name="截图.jpg", size=708, local_path=img),
            Attachment(file_id=7, name="资料", size=0, file_type=FileType.DIR),
        ]
        msg = Message(
            peer_ip="a", kind=MessageKind.IMAGE, text="/~#>4f5eef68<B~",
            direction=Direction.OUT, attachments=atts,
        )
        self.history.add_message(msg)

        back = self.history.recent_messages("a")[0]
        self.assertEqual(back.attachments[0].local_path, img, "local_path 丢了")
        self.assertTrue(back.attachments[1].is_directory, "文件夹被读成普通文件")
        self.assertEqual(back.kind, MessageKind.IMAGE)

    def test_legacy_attachment_string_still_loads(self) -> None:
        """老库（1.5.9 及以前）的 ``file_id_hex/name/size`` 格式还要认。"""
        from linx.store.history import _decode_attachments

        atts = _decode_attachments("10/报表.xlsx/4096;11/图片.png/2048")
        self.assertEqual([a.name for a in atts], ["报表.xlsx", "图片.png"])
        self.assertEqual(atts[0].size, 4096)
        self.assertEqual(_decode_attachments(""), [])
        self.assertEqual(_decode_attachments("坏数据"), [])

    def test_transfer_local_path_lookup(self) -> None:
        """§2.71：按 (对端, 附件名) 能从传输表查到落盘路径。

        收到的内嵌图落盘时被改名（``linx-<传输号>-<哈希>.jpg``），消息附件里
        记的是对端给的原名；重开聊天窗要把图再画出来，只能靠这张表牵线。
        """
        att = Attachment(file_id=3, name="截图-1.jpg", size=708)
        self.history.save_transfer(
            "t-9", "10.0.0.7", att, Direction.IN, "done", r"C:\x\linx-aa-bb.jpg", 708
        )
        self.assertEqual(
            self.history.transfer_local_path("10.0.0.7", "截图-1.jpg"),
            r"C:\x\linx-aa-bb.jpg",
        )
        # 对端或名字对不上就是空串（不能返回别人的文件）
        self.assertEqual(self.history.transfer_local_path("10.0.0.8", "截图-1.jpg"), "")
        self.assertEqual(self.history.transfer_local_path("10.0.0.7", "别的.jpg"), "")

    def test_clear_history_scoped(self) -> None:
        self.history.add_message(Message(peer_ip="a", text="1"))
        self.history.add_message(Message(peer_ip="b", text="2"))
        self.history.clear_history("a")
        self.assertEqual(self.history.recent_messages("a"), [])
        self.assertEqual(len(self.history.recent_messages("b")), 1)

    def test_view_clear_cursor_filters_but_keeps_rows(self) -> None:
        """§2.73：「消空内容」只记时间游标，记录**一条都不删**。

        聊天窗重开靠 ``recent_messages(since=游标)`` 拿到空列表，而
        「记录」窗口（不看 since）照样查得到 —— 这就是"清空显示"
        和"删除记录"的区别。
        """
        old = Message(peer_ip="a", text="清空前", timestamp=1_000.0)
        self.history.add_message(old)
        # py 3.9+：显式做一次调用，确保游标落在两条消息之间
        cursor = self.history.mark_view_cleared("a", ts=1_500.0)
        self.assertEqual(cursor, 1_500.0)
        self.assertEqual(self.history.view_cleared_at("a"), 1_500.0)
        new = Message(peer_ip="a", text="清空后", timestamp=2_000.0)
        self.history.add_message(new)

        self.assertEqual([m.text for m in self.history.recent_messages("a", since=cursor)],
                         ["清空后"])
        # 不带 since 就是全部（记录窗口走这条）
        self.assertEqual(
            [m.text for m in self.history.recent_messages("a")], ["清空前", "清空后"]
        )
        # 别的对端不受影响
        self.history.add_message(Message(peer_ip="b", text="别人的"))
        self.assertEqual(len(self.history.recent_messages("b")), 1)

    def test_view_clear_cursor_defaults_to_zero_and_can_be_dropped(self) -> None:
        self.assertEqual(self.history.view_cleared_at("nobody"), 0.0)
        self.history.mark_view_cleared("a")
        self.assertGreater(self.history.view_cleared_at("a"), 0.0)
        self.history.clear_view_cursor("a")
        self.assertEqual(self.history.view_cleared_at("a"), 0.0)

        self.history.clear_history()
        self.assertEqual(self.history.recent_messages("b"), [])

    def test_stats(self) -> None:
        self.history.save_peer(Peer(ip="a", name="A"))
        self.history.ensure_group("组")
        self.history.add_message(Message(peer_ip="a", text="x"))
        stats = self.history.stats()
        self.assertEqual(stats["peers"], 1)
        self.assertEqual(stats["messages"], 1)
        self.assertGreaterEqual(stats["groups"], 1)

    def test_no_persist_flag(self) -> None:
        """标记为不落盘的消息（如本地系统提示）不应写库。"""
        msg = Message(peer_ip="a", text="系统提示")
        msg._persist = False  # type: ignore[attr-defined]
        self.history.add_message(msg)
        self.assertEqual(self.history.recent_messages("a"), [])

    # ---- 离线队列 ----

    def test_offline_queue_fifo(self) -> None:
        self.history.enqueue_offline("u1", "a", "第一条")
        self.history.enqueue_offline("u2", "a", "第二条")
        self.history.enqueue_offline("u3", "b", "别人的")

        got = self.history.dequeue_offline("a")
        self.assertEqual(got, ["第一条", "第二条"])
        # 取出后应被清空，避免重复发送
        self.assertEqual(self.history.dequeue_offline("a"), [])
        self.assertEqual(self.history.dequeue_offline("b"), ["别人的"])

    # ---- 备份 ----

    def test_backup_and_restore(self) -> None:
        self.history.save_peer(Peer(ip="a", name="原始"))
        self.history.add_message(Message(peer_ip="a", text="原始消息"))

        backup = os.path.join(self.tmp.name, "backup.db")
        self.history.backup_to(backup)

        # 破坏现有数据
        self.history.clear_history()
        self.history.delete_peer("a")
        self.assertEqual(self.history.recent_messages("a"), [])

        # 还原
        self.history.restore_from(backup)
        self.assertEqual([m.text for m in self.history.recent_messages("a")], ["原始消息"])
        self.assertEqual(self.history.load_peers()[0].name, "原始")

    def test_flush_is_safe(self) -> None:
        self.history.save_peer(Peer(ip="a", name="A"))
        self.history.flush()  # 不应抛异常

    def test_restore_rejects_foreign_db_and_keeps_backup(self) -> None:
        import sqlite3

        self.history.add_message(Message(peer_ip="a", text="我的记录"))
        foreign = os.path.join(self.tmp.name, "foreign.db")
        conn = sqlite3.connect(foreign)
        conn.execute("CREATE TABLE other(x)")
        conn.commit()
        conn.close()
        with self.assertRaises(ValueError):
            self.history.restore_from(foreign)
        self.assertEqual(
            [m.text for m in self.history.recent_messages("a")], ["我的记录"]
        )

        good = os.path.join(self.tmp.name, "good.db")
        self.history.backup_to(good)
        self.history.restore_from(good)
        backups = [n for n in os.listdir(self.tmp.name) if ".before-restore-" in n]
        self.assertEqual(len(backups), 1, "还原前必须留下当前库的备份")

    def test_methods_are_safe_after_close(self) -> None:
        self.history.close()
        self.assertEqual(self.history.load_peers(), [])
        self.assertEqual(self.history.recent_messages("a"), [])
        self.assertEqual(self.history.search_messages("x"), [])
        self.history.add_message(Message(peer_ip="a", text="关闭后写入"))
        with self.assertRaises(RuntimeError):
            self.history.restore_from(self.db_path)


class TestExport(unittest.TestCase):
    def test_export_text_format(self) -> None:
        rows = [
            Message(peer_ip="a", text="你好", direction=Direction.OUT, timestamp=1700000000),
            Message(peer_ip="a", text="你也好", direction=Direction.IN, timestamp=1700000060),
            Message(peer_ip="a", direction=Direction.IN, timestamp=1700000120,
                    attachments=[Attachment(file_id=1, name="a.txt", size=1)],
                    kind=MessageKind.FILE),
            Message(peer_ip="a", direction=Direction.IN, timestamp=1700000180,
                    kind=MessageKind.KNOCK),
        ]
        text = export_messages_to_text(rows, "张三")
        self.assertIn("与 张三 的聊天记录", text)
        self.assertIn("我: 你好", text)
        self.assertIn("张三: 你也好", text)
        self.assertIn("a.txt", text)
        self.assertIn("[窗口抖动]", text)


class TestSettings(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "settings.json")

    def test_defaults_when_missing(self) -> None:
        s = Settings.load(self.path)
        self.assertEqual(s.port, 2425)
        # ★ 1.8.24（§2.113）：user_name 是**昵称**，不再兜底成系统登录名。
        #   以前这里断言 `s.user_name` 非空，正是那条兜底把"没设昵称"这个
        #   状态永久抹掉了（用户改了昵称界面上还是登录名，查都查不出来）。
        self.assertEqual(s.user_name, "", "没设昵称时 user_name 必须保持空")
        self.assertTrue(s.login_name, "应能推导出系统登录名")
        self.assertEqual(s.display_name, s.login_name, "显示名应回落到登录名")
        self.assertTrue(s.download_dir)

    def test_roundtrip(self) -> None:
        s = Settings.load(self.path)
        s.user_name = "测试用户"
        s.skin = "steel"
        s.port = 12345
        s.extra_subnets = ["192.168.2.10", "10.1.1.1"]
        s.opacity = 0.85
        s.save(self.path)

        back = Settings.load(self.path)
        self.assertEqual(back.user_name, "测试用户")
        self.assertEqual(back.skin, "steel")
        self.assertEqual(back.port, 12345)
        self.assertEqual(back.extra_subnets, ["192.168.2.10", "10.1.1.1"])
        self.assertAlmostEqual(back.opacity, 0.85)

    def test_v6_migrates_old_defaults(self) -> None:
        """v6 迁移（2027-01-01 用户要求）：默认皮肤 apple_light→steel、
        always_on_top 改默认不勾；用户自己挑过的皮肤不动、version 落到 6。"""
        import json as _json

        # 老默认配置（version 5、apple_light、置顶 True）→ 迁成新默认
        with open(self.path, "w", encoding="utf-8") as fh:
            _json.dump({"version": 5, "skin": "apple_light", "always_on_top": True}, fh)
        s = Settings.load(self.path)
        self.assertEqual(s.skin, "steel")
        self.assertFalse(s.always_on_top)
        self.assertEqual(s.version, 6)
        s.save(self.path)

        # 用户主动挑过的皮肤（如 apple_light 重新保存后 version=6）不再被改
        back = Settings.load(self.path)
        self.assertEqual(back.skin, "steel")   # 上面迁移后保存的就是 steel
        back.skin = "apple_light"
        back.save(self.path)
        again = Settings.load(self.path)
        self.assertEqual(again.skin, "apple_light", "迁移只跑一次，用户再挑回不被改")
        # 用户主动开回置顶也不再被覆盖
        again.always_on_top = True
        again.save(self.path)
        self.assertTrue(Settings.load(self.path).always_on_top)

    def test_dead_download_dir_falls_back_without_being_persisted(self) -> None:
        """下载目录"建不出来"时要退回默认目录，且**不许改掉用户存的值**。

        真实场景（1.8.14，2026-11-08 用户重装系统后）：配置里还是旧用户名的
        ``C:/Users/<旧用户名>/Desktop``，那个目录没了、父目录还在，
        ``makedirs()`` 直接 ``[WinError 5] 拒绝访问`` ⇒ 收图收文件全失败。

        这里用"父路径是个文件"来稳定复现"建不出来"（Windows/Linux 一致，
        且不需要管理员权限）。
        """
        s = Settings.load(self.path)
        blocker = os.path.join(self.tmp.name, "blocker")
        with open(blocker, "w", encoding="utf-8") as fh:
            fh.write("x")
        dead = os.path.join(blocker, "recv")
        s.download_dir = dead
        s.save(self.path)

        back = Settings.load(self.path)
        self.assertNotEqual(back.download_dir, dead, "死路径必须被兜底")
        self.assertTrue(os.path.isdir(back.download_dir), back.download_dir)
        self.assertEqual(getattr(back, "_download_dir_reset_from", ""), dead)

        # ★ 兜底值只活在内存里：磁盘上还是用户原来那个路径。
        #   否则"网络盘暂时没挂上"也会把用户的设置永久改掉。
        with open(self.path, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["download_dir"], dead)

    def test_usable_download_dir_is_left_alone(self) -> None:
        s = Settings.load(self.path)
        alive = os.path.join(self.tmp.name, "recv-ok")
        os.makedirs(alive)
        s.download_dir = alive
        s.save(self.path)
        back = Settings.load(self.path)
        self.assertEqual(back.download_dir, alive)
        self.assertEqual(getattr(back, "_download_dir_reset_from", ""), "")

    def test_network_download_dir_is_never_probed(self) -> None:
        """UNC / ``//host`` 路径**一次都不许碰**。

        ``isdir``/``makedirs`` 打到没挂上的共享上会卡十几秒，而 ``load()``
        是启动期同步调用的 —— 卡住就是"双击没反应"。网络盘连不上该由用户自己
        决定怎么处理，不该被悄悄改成默认目录。
        """
        s = Settings.load(self.path)
        unc = r"\\nas\share\linx"
        s.download_dir = unc
        s.save(self.path)
        back = Settings.load(self.path)
        self.assertEqual(back.download_dir, unc, "网络路径必须原样保留")
        self.assertEqual(getattr(back, "_download_dir_reset_from", ""), "")

    def test_unknown_fields_ignored(self) -> None:
        """旧版本读新配置（或反过来）不能崩。"""
        import json

        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump({"user_name": "张三", "未来才有的字段": 42, "port": 2425}, fh)

        s = Settings.load(self.path)
        self.assertEqual(s.user_name, "张三")
        self.assertFalse(hasattr(s, "未来才有的字段"))

    def test_corrupt_file_falls_back(self) -> None:
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("{ 这不是合法 JSON")
        s = Settings.load(self.path)  # 不应抛异常
        self.assertEqual(s.port, 2425)

    def test_non_object_and_bad_types_fall_back(self) -> None:
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump([], fh)
        self.assertEqual(Settings.load(self.path).port, 2425)
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump({"version": "abc", "port": "2444", "save_history": "yes"}, fh)
        s = Settings.load(self.path)
        self.assertEqual(s.port, 2425)
        self.assertTrue(s.save_history)

    def test_import_rejects_non_object_and_drops_bad_types(self) -> None:
        mgr = SettingsManager(self.path)
        bad = os.path.join(self.tmp.name, "bad.json")
        with open(bad, "w", encoding="utf-8") as fh:
            fh.write("[]")
        with self.assertRaises(ValueError):
            mgr.import_json(bad)
        with open(bad, "w", encoding="utf-8") as fh:
            json.dump({"port": "oops", "user_name": "张三"}, fh)
        mgr.import_json(bad)
        self.assertEqual(mgr.settings.port, 2425)
        self.assertEqual(mgr.settings.user_name, "张三")

    def test_atomic_save_leaves_no_temp(self) -> None:
        s = Settings.load(self.path)
        s.save(self.path)
        leftovers = [n for n in os.listdir(self.tmp.name) if n.startswith(".settings-")]
        self.assertEqual(leftovers, [], "原子写入不应留下临时文件")

    def test_new_network_fields(self) -> None:
        s = Settings.load(self.path)
        self.assertEqual(s.refresh_interval, 0)
        self.assertEqual(s.offline_timeout, 180)
        self.assertTrue(s.dedupe_by_host)



class TestRuntimeFilesLiveInDataSubdir(unittest.TestCase):
    """★★ 1.9.98：运行期文件全部收进 ``<exe目录>/data``，发版目录保持干净。

    用户 2026-12-10 截图：exe 旁边除了 ``_internal / skins / LinX.exe /
    settings.json``，还躺着 linx.db(-shm/-wal)、linx.log、linx-crash.log、
    接收文件 —— 分不清哪些是程序的、哪些是自己的数据。
    """

    def setUp(self) -> None:
        import tempfile

        from linx.store import config as cfg

        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.home = self._tmp.name
        self._old_home = os.environ.get(cfg.HOME_ENV)
        os.environ[cfg.HOME_ENV] = self.home
        cfg._reset_home_cache()  # noqa: SLF001
        self.cfg = cfg

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop(self.cfg.HOME_ENV, None)
        else:
            os.environ[self.cfg.HOME_ENV] = self._old_home
        self.cfg._reset_home_cache()  # noqa: SLF001

    def test_runtime_files_are_contained(self) -> None:
        for name in ("linx.db", "linx.log", "linx-crash.log"):
            with open(os.path.join(self.home, name), "w", encoding="utf-8") as fh:
                fh.write("x")
        with open(os.path.join(self.home, "settings.json"), "w", encoding="utf-8") as fh:
            fh.write("{}")

        target = self.cfg.data_dir()
        self.assertEqual(os.path.basename(target), self.cfg.DATA_SUBDIR_NAME)
        for name in ("linx.db", "linx.log", "linx-crash.log"):
            self.assertTrue(os.path.exists(os.path.join(target, name)), f"{name} 应搬进 data/")
            self.assertFalse(os.path.exists(os.path.join(self.home, name)), f"{name} 不该留在根目录")
        self.assertTrue(
            os.path.exists(os.path.join(self.home, "settings.json")),
            "settings.json 属于随包文件，必须留在 exe 目录",
        )

    def test_receive_dir_lives_under_data(self) -> None:
        target = self.cfg.data_dir()
        self.assertEqual(os.path.dirname(self.cfg._default_download_dir()), target)  # noqa: SLF001


if __name__ == "__main__":
    unittest.main(verbosity=2)
