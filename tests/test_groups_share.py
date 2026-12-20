"""群聊（§2.82）与文件共享（§2.83）的回归测试。

三层都钉：

  * **数据层** —— 群表容错、``0x7B`` 附加段编解码、共享清单 JSON、路径安全；
  * **引擎层** —— 发群消息只发给在线成员、落一条群会话；收到陌生群号自动建群；
    共享下载**自动接收**（点过下载才算，且会过期）；
  * **界面层** —— 两个窗口能建起来、群窗发消息会调引擎、共享窗按 IP 选中好友。

引擎测试**不启动网络**：只构造 ``LinxEngine``，把对端塞进 ``service.peers``，
再把真正的发送方法换成记录器。这样既不占端口、也不受本机防火墙影响
（要验的是"该不该发、发给了谁"，不是 UDP 通不通 —— 那是 ``test_engine`` 的事）。
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QSize, Qt, Signal  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QHeaderView  # noqa: E402

from linx.core.engine import EngineCallbacks, LinxEngine  # noqa: E402
from linx.model import groups as groups_mod  # noqa: E402
from linx.model import share as share_io  # noqa: E402
from linx.model.message import Direction, Message, MessageKind  # noqa: E402
from linx.model.peer import Peer  # noqa: E402
from linx.net.service import LinxService  # noqa: E402
from linx.net.transport import primary_mac  # noqa: E402
from linx.protocol import packet as pkt  # noqa: E402
from linx.protocol import group_message as gmsg  # noqa: E402
from linx.protocol.attachment import Attachment  # noqa: E402
from linx.protocol.constants import Command  # noqa: E402
from linx.protocol.group_message import GroupMessage  # noqa: E402
from linx.store.config import Settings  # noqa: E402
from linx.store.history import History  # noqa: E402

ALICE = "192.168.1.11"
BOB = "192.168.1.12"

#: 原版群的 8 位十六进制标识（报文里那个，不是我们自己的群号）
WIRE_GID = "4422a61d"


# --------------------------------------------------------------------------
# 数据层
# --------------------------------------------------------------------------

class TestGroupModel(unittest.TestCase):
    def test_normalize_drops_bad_entries_and_dedupes(self) -> None:
        raw = [
            {"id": "a1", "name": "研发组", "members": [ALICE, ALICE, BOB]},
            {"id": "a1", "name": "重复群号"},          # 后到的同号丢掉
            {"id": "", "name": "没有群号"},            # 没群号没法收消息
            {"id": "b2", "name": ""},                 # 没名字没法显示
            "不是字典",
            {"id": "c3", "name": "运维组"},            # 没 members 也算合法
        ]
        out = groups_mod.normalize(raw)
        self.assertEqual([g["id"] for g in out], ["a1", "c3"])
        self.assertEqual(out[0]["members"], [ALICE, BOB], "成员要去重且保序")
        self.assertEqual(out[1]["members"], [])

    def test_normalize_handles_garbage(self) -> None:
        self.assertEqual(groups_mod.normalize(None), [])
        self.assertEqual(groups_mod.normalize({"id": "a"}), [])
        self.assertEqual(groups_mod.normalize("x"), [])

    def test_group_session_id_round_trip(self) -> None:
        sid = groups_mod.group_session_id("a1b2")
        self.assertEqual(sid, "grp:a1b2")
        self.assertTrue(groups_mod.is_group_session(sid))
        self.assertEqual(groups_mod.group_id_of(sid), "a1b2")
        # 真实 IP 不能被误判成群会话
        self.assertFalse(groups_mod.is_group_session(ALICE))
        self.assertEqual(groups_mod.group_id_of(ALICE), "")

    def test_message_text_prefixes_sender(self) -> None:
        self.assertEqual(groups_mod.group_message_text("张三", "你好"), "张三: 你好")
        self.assertEqual(groups_mod.group_message_text("", "你好"), "你好")

    def test_split_sender_round_trip(self) -> None:
        text = groups_mod.group_message_text("张三", "收到")
        self.assertEqual(groups_mod.split_sender(text), ("张三", "收到"))

    def test_split_sender_without_prefix_keeps_text(self) -> None:
        """自己发的群消息没有前缀（正文就是正文），不能把前半句当名字切走。"""
        self.assertEqual(groups_mod.split_sender("这周五评审"), ("", "这周五评审"))
        self.assertEqual(groups_mod.split_sender(""), ("", ""))
        # 冒号后面没空格的不算前缀（昵称里带冒号的也不会被误切）
        self.assertEqual(groups_mod.split_sender("时间:16:23"), ("", "时间:16:23"))

    def test_split_sender_only_splits_first_colon(self) -> None:
        """正文里再有 ": " 也归正文 —— 12:30 这种时间不能被吞掉。"""
        text = groups_mod.group_message_text("李四", "会议 12: 30 开始")
        self.assertEqual(groups_mod.split_sender(text), ("李四", "会议 12: 30 开始"))


class TestShareModel(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.dir = self.root.name
        with open(os.path.join(self.dir, "报告.pdf"), "wb") as fh:
            fh.write(b"x" * 2048)
        os.makedirs(os.path.join(self.dir, "素材"), exist_ok=True)
        with open(os.path.join(self.dir, "素材", "a.png"), "wb") as fh:
            fh.write(b"y" * 100)

    def test_list_entries_one_level_only(self) -> None:
        entries = share_io.list_entries(self.dir)
        names = [e["name"] for e in entries]
        self.assertEqual(names, ["报告.pdf", "素材"])
        pdf = next(e for e in entries if e["name"] == "报告.pdf")
        self.assertEqual(pdf["size"], 2048)
        self.assertFalse(pdf["dir"])
        folder = next(e for e in entries if e["name"] == "素材")
        self.assertTrue(folder["dir"])
        self.assertEqual(folder["size"], 100, "目录给的是里面文件的总大小")

    def test_list_entries_skips_dotfiles_and_symlinks(self) -> None:
        open(os.path.join(self.dir, ".hidden"), "w").close()
        names = [e["name"] for e in share_io.list_entries(self.dir)]
        self.assertNotIn(".hidden", names)

    def test_list_json_is_ascii_only(self) -> None:
        """载荷必须是纯 ASCII：报文可能按 GBK 编，中文字面量会烂掉。"""
        text = share_io.encode_list(share_io.list_entries(self.dir))
        self.assertTrue(all(ord(ch) < 128 for ch in text), text)
        back = share_io.decode_list(text)
        self.assertEqual([e["name"] for e in back], ["报告.pdf", "素材"])

    def test_decode_list_survives_garbage(self) -> None:
        self.assertEqual(share_io.decode_list("不是 json"), [])
        self.assertEqual(share_io.decode_list("{}"), [])
        self.assertEqual(share_io.decode_list('[{"name": ""}]'), [])

    def test_decode_list_bad_numbers_keep_the_entry(self) -> None:
        got = share_io.decode_list(
            '[{"name": "a.txt", "size": "1.2MB", "mtime": "x"}, '
            '{"name": "b.txt", "size": "12"}]'
        )
        self.assertEqual([e["name"] for e in got], ["a.txt", "b.txt"])
        self.assertEqual([e["size"] for e in got], [0, 12])

    def test_decode_name(self) -> None:
        self.assertEqual(share_io.decode_name(share_io.encode_name("报告.pdf")), "报告.pdf")
        self.assertEqual(share_io.decode_name("不是 json"), "")

    def test_resolve_blocks_traversal(self) -> None:
        self.assertIsNone(share_io.resolve(self.dir, "../secret.txt"))
        self.assertIsNone(share_io.resolve(self.dir, "sub/secret.txt"))
        self.assertIsNone(share_io.resolve(self.dir, ".."))
        self.assertIsNone(share_io.resolve(self.dir, ""))
        self.assertIsNone(share_io.resolve(self.dir, "不存在.txt"))
        self.assertTrue(share_io.resolve(self.dir, "报告.pdf"))
        self.assertTrue(share_io.resolve(self.dir, "素材"))

    def test_resolve_blocks_symlink_escape(self) -> None:
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        secret = os.path.join(outside.name, "secret.txt")
        with open(secret, "w", encoding="utf-8") as fh:
            fh.write("机密")
        link = os.path.join(self.dir, "看起来正常.txt")
        try:
            os.symlink(secret, link)
        except (OSError, NotImplementedError):  # 没有建链接的权限就跳过
            self.skipTest("本机不能建符号链接")
        self.assertIsNone(share_io.resolve(self.dir, "看起来正常.txt"))

    def test_human_size(self) -> None:
        self.assertEqual(share_io.human_size(0), "0 B")
        self.assertEqual(share_io.human_size(2048), "2.0 KB")
        self.assertEqual(share_io.human_size(1234567), "1.2 MB")
        self.assertEqual(share_io.human_size(None), "0 B")


# --------------------------------------------------------------------------
# 引擎层
# --------------------------------------------------------------------------

class _EngineCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.settings = Settings(user_name="我", port=2425)
        self.settings.save_history = True
        self.history = History(os.path.join(self.tmp.name, "linx.db"))
        self.addCleanup(self.history.close)
        self.changes: list[dict] = []
        self.logs: list[str] = []
        self.engine = LinxEngine(
            self.settings,
            history=self.history,
            host_name="测试机",
            callbacks=EngineCallbacks(
                groups_changed=self.changes.append,
                log=self.logs.append,
                share_list=lambda ip, e: self.logs.append(f"清单 {ip}:{len(e)}"),
            ),
        )
        # 网络不动：把真正的发送方法换成记录器
        self.sent: list[tuple] = []
        # 1.8.0 起群消息只走组播（`0x400023`），不再按成员单播。
        # 记成 ("grp", wire_gid, seq, 正文)，断言直接看这条。
        self.engine.service.send_group_datagram = (
            lambda gid, seq, text: self.sent.append(("grp", gid, seq, text)) or True
        )
        # 1.6.5 起两条都多了一个"相对路径"参数（共享改成一条目录、可进去）。
        # 根层那一路（路径为空）仍记成老形状，老断言不用跟着改。
        self.engine.service.send_share_request = (
            lambda peer, path="": self.sent.append(
                ("ask", peer.ip) if not path else ("ask-dir", peer.ip, path)
            )
        )
        self.engine.service.send_share_get = (
            lambda peer, name, rel_path="": self.sent.append(
                ("get", peer.ip, name) if not rel_path
                else ("get-dir", peer.ip, rel_path, name)
            )
        )
        self.engine.service.send_share_list = (
            lambda peer, entries: self.sent.append(("ans", peer.ip, len(entries)))
        )
        # §2.84 原版通道的四个发送方法同样只记录不上网
        self.engine.service.send_orig_share_request = (
            lambda peer, public=True, extra="": self.sent.append(
                ("linx-ask", peer.ip, "pub" if public else "pwd")
                + ((extra,) if extra else ())
            )
        )
        self.engine.service.send_share_password = (
            lambda peer, pwd: self.sent.append(("linx-pwd", peer.ip, pwd))
        )
        self.engine.service.send_share_answer = (
            lambda peer, payload, public=True: self.sent.append(
                ("linx-ans", peer.ip, payload, "pub" if public else "pwd")
            )
        )
        # 1.6.2：原版通道的「下载 / 打开子目录」
        self.engine.service.send_share_download = (
            lambda peer, index, hhmm="": self.sent.append(
                ("linx-get", peer.ip, index, hhmm)
            )
        )
        self.engine.service.send_share_open_dir = (
            lambda peer, index, hhmm="", rel_path="": self.sent.append(
                ("linx-open", peer.ip, index, hhmm, rel_path)
            )
        )

    def online(self, *ips: str) -> None:
        for ip in ips:
            self.engine.service.peers[ip] = Peer(ip=ip, name=f"用户{ip[-2:]}")

    # ---- 群：1.8.0 起只走原版通道（组播 0x400023）----

    def make_group(
        self, name: str = "研发组", members: tuple[str, ...] = (ALICE,),
        wire_gid: str = WIRE_GID,
    ) -> dict:
        """建一个**能上组播**的群：有 ``wire_gid`` 才有通道。"""
        group = groups_mod.create(self.engine.groups(), name, list(members))
        group["wire_gid"] = wire_gid
        return group

    def wire_in(
        self, wire_gid: str, text: str, sender: str = "张三",
        seq: int = 1, ip: str = ALICE,
    ) -> None:
        """模拟收到一条组播群消息（已经过解密/解析的形状）。"""
        self.engine._on_group_wire(
            GroupMessage(
                command=gmsg.CMD_GROUP_TEXT,
                key="AABBCCDDEEFF",
                sender_name=sender,
                sender_host="PC",
                packet_no=seq,
                gid=wire_gid,
                seq=seq,
                text=text,
                kind="text",
                raw_payload=b"",
            ),
            ip,
        )


class TestGroupEngine(_EngineCase):
    def test_leave_notice_removes_member_and_records_system_line(self) -> None:
        """``0xC8`` 退群通知：成员摘掉 + 群里落一行系统提示（§2.98）。

        用户上一轮就是被"原版没退新群，成员表里却少了人 / 多了人"搞混的，
        所以这两件事必须一起成立：**表要跟着变，聊天区要留痕**。
        """
        group = self.make_group(members=(ALICE, BOB))
        text = "(PC-A)(AABBCCDDEEFF) 离开了此群."
        self.engine._on_group_member_leave(
            WIRE_GID, 30108790, ALICE, "AABBCCDDEEFF", text
        )
        self.assertEqual(group["members"], [BOB], "退群的人要从成员表摘掉")
        self.assertTrue(self.changes, "成员变了要通知界面刷新")

        sid = groups_mod.group_session_id(group["id"])
        conv = self.engine.conversation(sid)
        notes = [m for m in conv.messages if m.kind == MessageKind.SYSTEM]
        self.assertEqual([m.text for m in notes], [text], "原文照抄，一个字不改")
        # 系统行也要能查（与聊天窗"本地提示进历史库"同一口径）
        rows = self.engine.history_messages(sid)
        self.assertIn(text, [m.text for m in rows])

    def test_leave_notice_for_unknown_group_is_ignored(self) -> None:
        """不认识的群标识直接丢 —— 不能凭一条通知往用户群表里塞东西。"""
        before = len(self.engine.groups())
        self.engine._on_group_member_leave(
            "0badf00d", 1, ALICE, "AABBCCDDEEFF", "(x)(AABBCCDDEEFF) 离开了此群."
        )
        self.assertEqual(len(self.engine.groups()), before)

    def test_kick_notice_removes_leaver_not_datagram_sender(self) -> None:
        """★★ 群主「向选择的用户发送退群消息」：摘的是**被踢的人**，不是发通知的人。

        用户实测：群管理里勾人发退群消息，原版那边群员退了，复刻版里
        `deepos` 还挂在群里。根因是 0xC8 的**源 IP = 群主**（谁发报文谁就是
        源），而"离开的人"写在正文/封套的 MAC 里。旧版直接
        ``remove_members(group, [源IP])`` ⇒ 把群主摘了、被踢的 deepos 留下。

        这里把源 IP 与离开者 MAC 故意错开，钉死必须按 MAC 反查成员。
        """
        owner_ip = "192.168.1.30"       # 发通知的群主（= 报文源 IP）
        leaver_ip = "192.168.1.31"      # 被踢的 deepos
        leaver_mac = "00155D0DEEAD"
        leaver_host = "DEEPOS-PC"

        group = self.make_group(members=(owner_ip, leaver_ip, BOB))
        # 复刻版从 deepos 的 0xC6 上报 / 入站封套里学到过它的 MAC 与主机名
        self.engine._group_macs[leaver_ip] = leaver_mac      # noqa: SLF001
        self.engine.service.peers[leaver_ip] = Peer(
            ip=leaver_ip, host=leaver_host, name="deepos"
        )
        self.engine.service.peer_macs[leaver_ip] = leaver_mac

        text = f"({leaver_host})({leaver_mac}) 离开了此群."
        # 关键：ip 传群主（源），mac/text 携带离开者身份
        self.engine._on_group_member_leave(
            WIRE_GID, 30108792, owner_ip, leaver_mac, text
        )

        self.assertNotIn(leaver_ip, group["members"], "被踢的 deepos 必须摘掉")
        self.assertIn(owner_ip, group["members"], "发通知的群主不能被误摘")
        self.assertIn(BOB, group["members"])

    def test_leave_notice_falls_back_to_sender_ip_when_mac_unknown(self) -> None:
        """反查不到离开者 MAC 时退回源 IP —— 自退群场景（源=离开者）仍要能摘。"""
        group = self.make_group(members=(ALICE, BOB))
        # 不登记任何 MAC ⇒ 反查不到，只能按源 IP
        self.engine._on_group_member_leave(
            WIRE_GID, 30108793, ALICE, "AABBCCDDEEFF", "(PC-A)(AABBCCDDEEFF) 离开了此群."
        )
        self.assertEqual(group["members"], [BOB])

    def test_kicked_member_cannot_come_back_via_presence_or_message(self) -> None:
        """★★ 被踢的人靠 C6 心跳 / 群消息把自己加回来 ——「退了个寂寞」。

        用户实测：本机踢掉原版用户后，原版过一会在自己那边又出现了；
        再往群里发一条消息，两个复刻版的群成员列表里都出现了原版用户。
        根因是 `_on_group_presence` / `_on_group_wire` 无条件 add_members。
        """
        owner_ip = "192.168.1.40"
        kicked_ip = "192.168.1.41"
        kicked_mac = "00155D0FBEEF"

        group = self.make_group(members=(owner_ip, kicked_ip))
        self.engine._group_macs[kicked_ip] = kicked_mac      # noqa: SLF001

        # 群主代发针对 kicked_ip 的退群通知
        self.engine._on_group_member_leave(
            WIRE_GID, 30108794, owner_ip, kicked_mac,
            f"(KICKED)({kicked_mac}) 离开了此群.",
        )
        self.assertNotIn(kicked_ip, group["members"])

        # 心跳回加：必须挡住
        self.engine._on_group_presence(
            WIRE_GID, 30108795, kicked_ip, kicked_mac
        )
        self.assertNotIn(kicked_ip, group["members"], "C6 心跳把被踢的人加回来了")

        # 群消息回加：必须挡住
        self.engine._on_group_wire(
            GroupMessage(
                command=gmsg.CMD_GROUP_TEXT,
                key=kicked_mac, sender_name="kicked", sender_host="KICKED",
                packet_no=1, gid=WIRE_GID, seq=30108796,
                text="kicked: 我还在", kind="text", raw_payload=b"",
            ),
            kicked_ip,
        )
        self.assertNotIn(kicked_ip, group["members"], "群消息把被踢的人加回来了")

    def test_being_kicked_removes_the_whole_group_locally(self) -> None:
        """★★ 收到指向**自己 MAC** 的退群通知 = 我被踢了 ⇒ 整个群退掉。

        用户实测：本机向 deepos 虚机发退群消息，原版那边退了，deepos 这个
        复刻版还挂在群里 —— 因为旧版只尝试从"我的成员表"摘我自己，
        可我的成员表里压根没有我自己，于是一动不动、还继续发 C6。
        """
        from linx.net.transport import primary_mac as _pmac
        from unittest.mock import patch

        owner_ip = "192.168.1.50"
        my_mac = _pmac().strip().upper() or "AABBCCDDEEFF"
        group = self.make_group(members=(owner_ip, BOB))

        with patch("linx.core.engine.primary_mac", return_value=my_mac):
            self.engine._on_group_member_leave(
                WIRE_GID, 30108797, owner_ip, my_mac,
                f"(ME)({my_mac}) 离开了此群.",
            )
        self.assertNotIn(group["id"], [g["id"] for g in self.engine.groups()],
                         "被踢后整个群要从本地移除")

    def test_left_group_is_not_recreated_by_later_multicast(self) -> None:
        """★★ 1.9.92（§2.255）：退群后同 gid 的组播不许把群重建回来。

        组播在网络层屏蔽不了 —— 用户实测「踢出群了还能收到群消息」。
        客户端能做的、也必须做的，是**收到但不显示、不建群**：别人一条
        群文本或一条 C6 心跳过来，`group is None` 就 `attach_wire` 的话，
        刚退掉的群立刻复活。
        """
        group = self.make_group(members=(ALICE, BOB))
        with patch.object(self.engine.service, "send_group_leave", return_value=True):
            self.assertTrue(self.engine.leave_group(group["id"]))
        self.assertIn(WIRE_GID.lower(), self.engine._left_groups)

        self.wire_in(WIRE_GID, "退群了还能收到我", seq=41001)
        self.assertIsNone(
            groups_mod.find_by_wire(self.engine.groups(), WIRE_GID),
            "退群后一条组播消息把群重建回来了",
        )
        self.engine._on_group_presence(WIRE_GID, 41002, ALICE, "AABBCCDDEEFF")
        self.assertIsNone(
            groups_mod.find_by_wire(self.engine.groups(), WIRE_GID),
            "退群后一条 C6 心跳把群重建回来了",
        )
        self.assertEqual(self.engine.groups(), [])

    def test_reaccept_invite_clears_left_group(self) -> None:
        """重新接受邀请 = 重新入群：已退标记必须清掉，否则真消息全被丢。"""
        from linx.protocol import group_invite as gi

        group = self.make_group(members=(ALICE,))
        with patch.object(self.engine.service, "send_group_leave", return_value=True):
            self.engine.leave_group(group["id"])
        self.assertIn(WIRE_GID.lower(), self.engine._left_groups)

        inv = gi.GroupInvite(
            wire_gid=WIRE_GID, number="1000000000", name="991",
            owner_mac="AABBCCDDEEFF", seq=1,
        )
        self.engine.accept_group_invite(inv, ALICE)
        self.assertNotIn(WIRE_GID.lower(), self.engine._left_groups)
        self.wire_in(WIRE_GID, "重新入群后的第一条", seq=41003)
        self.assertIsNotNone(
            groups_mod.find_by_wire(self.engine.groups(), WIRE_GID),
            "重新入群后正常群消息必须能进群",
        )

    def test_sends_one_datagram_to_the_group(self) -> None:
        """群消息**只发一份到组播**，不再按成员逐个单播（1.8.0）。"""
        group = self.make_group(members=(ALICE, BOB))
        self.online(ALICE)
        sent, offline = self.engine.send_group_message(group["id"], "开会了")
        self.assertEqual((sent, offline), (1, []))
        self.assertEqual(len(self.sent), 1, "一条消息只该发一次")
        kind, gid, seq, text = self.sent[0]
        self.assertEqual((kind, gid, text), ("grp", WIRE_GID, "开会了"))
        self.assertGreater(seq, 0, "seq 是去重键，必须给个递增的大数")

    def test_seq_increases_between_messages(self) -> None:
        group = self.make_group()
        self.engine.send_group_message(group["id"], "一")
        self.engine.send_group_message(group["id"], "二")
        self.assertLess(self.sent[0][2], self.sent[1][2], "seq 必须单调递增")

    # ---- 1.8.1：seq 要压过「群水位」（§2.89 ⑮，实测出来的硬约束）----

    def test_seq_is_boot_milliseconds_not_epoch(self) -> None:
        """★ seq 取**开机毫秒**，不是 epoch 毫秒。

        原版只收 seq 不落后于群水位的消息，而水位是**全群一份**的。原版自己的
        seq 是 GetTickCount（实测 140 万~600 万），我们若发 epoch 毫秒（7 亿以上），
        一旦被记成水位，全群其他人那些百万级的消息就再也进不来了。
        """
        from unittest import mock

        group = self.make_group()
        with mock.patch("linx.core.engine.time.monotonic", lambda: 123.5):
            self.engine.send_group_message(group["id"], "在吗")
        self.assertEqual(self.sent[0][2], 123500, "seq 应该等于开机毫秒")

    def test_seq_goes_above_the_group_watermark(self) -> None:
        """群水位高于本地开机毫秒时（例如别人开机更久），必须压过水位 +1。"""
        group = self.make_group()
        self.wire_in(WIRE_GID, "别人发的大号", seq=900_000_000)
        self.engine.send_group_message(group["id"], "我接上")
        self.assertEqual(self.sent[0][2], 900_000_001)

    def test_incoming_small_seq_does_not_lower_the_watermark(self) -> None:
        group = self.make_group()
        self.wire_in(WIRE_GID, "大号", seq=800_000_000)
        self.wire_in(WIRE_GID, "小号（会被原版丢掉的那类）", seq=5)
        self.engine.send_group_message(group["id"], "我")
        self.assertEqual(self.sent[0][2], 800_000_001, "水位只能升不能降")

    def test_group_without_wire_gid_cannot_send(self) -> None:
        """没有群标识就发不出去，而且**必须明说**（守卫本身不能丢）。

        ★ 1.8.2 起 ``create()`` 会自动补上群标识，所以这里手动清空 ——
        守的是"老配置里那种没有 wire_gid 的群"仍然不会静默失败。
        """
        group = groups_mod.create(self.engine.groups(), "本地群", [ALICE])
        group["wire_gid"] = ""
        self.assertEqual(self.engine.send_group_message(group["id"], "开会了"), (0, []))
        self.assertEqual(self.sent, [])

    def test_created_group_gets_wire_gid_from_its_number(self) -> None:
        """★ 1.8.2：本地建的群**也要有**群标识 —— 它就是群号码的十六进制。

        没有它这个群发不出消息、也邀请不了人（§2.90 定案：原版群号
        ``3956353111`` 的报文里群标识正是 ``ebd12857``）。1.8.0~1.8.1 留空，
        用户建完群点发送只有一句"没有原版群标识"，等于群功能是废的。
        """
        group = groups_mod.create(self.engine.groups(), "本地群", [ALICE])
        self.assertTrue(group["wire_gid"], "建群必须自动带上群标识")
        self.assertEqual(group["wire_gid"], "%08x" % int(group["no"]))
        self.assertLessEqual(int(group["no"]), 0xFFFFFFFF, "群号码必须装得进 uint32")
        self.assertEqual(self.engine.send_group_message(group["id"], "开会了"), (1, []))

    def test_outgoing_message_goes_to_group_session_only(self) -> None:
        group = self.make_group(members=(ALICE,))
        self.engine.send_group_message(group["id"], "开会了")
        sid = groups_mod.group_session_id(group["id"])
        rows = self.history.recent_messages(sid)
        self.assertEqual([m.text for m in rows], ["开会了"])
        self.assertEqual(rows[0].direction, Direction.OUT)
        self.assertEqual(rows[0].peer_name, "研发组")
        # 成员私聊会话里**不该**多出这一条（否则记录窗里会出现 N 遍）
        self.assertEqual(self.history.recent_messages(ALICE), [])

    def test_empty_text_is_ignored(self) -> None:
        group = self.make_group()
        self.assertEqual(self.engine.send_group_message(group["id"], "   "), (0, []))
        self.assertEqual(self.sent, [])

    def test_unknown_group_id_does_nothing(self) -> None:
        self.assertEqual(self.engine.send_group_message("nope", "hi"), (0, []))

    def test_incoming_message_creates_group_and_lands_in_session(self) -> None:
        self.wire_in("g1", "你好")
        sid = groups_mod.group_session_id(self.engine.groups()[0]["id"])
        rows = self.history.recent_messages(sid)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].text, "张三: 你好", "群消息要带发言人前缀")
        self.assertEqual(rows[0].peer_name, "原版群 g1", "会话名是群名，不是发言人")
        self.assertEqual(rows[0].direction, Direction.IN)

        registry = self.engine.groups()
        self.assertEqual(len(registry), 1)
        self.assertEqual(registry[0]["wire_gid"], "g1", "必须记住原版群标识")
        self.assertEqual(registry[0]["members"], [ALICE], "发消息的人自动进群")
        self.assertTrue(self.changes, "自动建群必须通知上层落盘")

    def test_incoming_message_adds_new_member(self) -> None:
        group = self.make_group(members=(ALICE,))
        self.wire_in(WIRE_GID, "我也在", sender="李四", ip=BOB)
        self.assertEqual(group["members"], [ALICE, BOB])
        self.assertTrue(self.changes)

    def test_incoming_message_does_not_rename_group(self) -> None:
        """群名**不在**群消息里（只有 gid），所以收到消息绝不能改本地群名。"""
        group = self.make_group(name="研发组")
        self.changes.clear()
        self.wire_in(WIRE_GID, "你好")
        self.assertEqual(group["name"], "研发组")
        self.assertFalse(self.changes, "不该因为一条消息就发群变更")

    def test_unknown_group_gets_placeholder_name(self) -> None:
        self.wire_in("g9", "hi")
        self.assertEqual(self.engine.groups()[0]["name"], "原版群 g9")

    def test_groups_heals_bad_settings(self) -> None:
        self.settings.chat_groups = [{"id": "a", "name": "好群"}, {"id": "", "name": "坏"}]
        self.assertEqual([g["id"] for g in self.engine.groups()], ["a"])
        self.assertEqual(len(self.settings.chat_groups), 1, "规范化结果要回写")


class TestShareEngine(_EngineCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.dir = self.root.name
        with open(os.path.join(self.dir, "报告.pdf"), "wb") as fh:
            fh.write(b"x" * 100)
        self.settings.share_dir = self.dir
        self.settings.share_enabled = True

    def test_entries_require_enabled(self) -> None:
        self.assertEqual(len(self.engine.share_entries()), 1)
        self.settings.share_enabled = False
        self.assertEqual(self.engine.share_entries(), [])

    def test_share_a_single_file_and_a_folder_together(self) -> None:
        """★ 可以共享单个文件，也可以一次共享好几个（1.6.6）。

        原版根清单里本来就能同时出现目录和文件（`||` 分隔的实测样本），
        1.6.5 只支持一个目录是错的。
        """
        with tempfile.TemporaryDirectory() as folder:
            os.makedirs(os.path.join(folder, "soft"))
            solo = os.path.join(folder, "a.txt")
            with open(solo, "w", encoding="utf-8") as fp:
                fp.write("12345")
            self.settings.share_items = [os.path.join(folder, "soft"), solo]
            self.settings.share_enabled = True
            entries = self.engine.share_entries()
        self.assertEqual([e["name"] for e in entries], ["soft", "a.txt"])
        self.assertEqual([e["dir"] for e in entries], [True, False])
        self.assertEqual(entries[1]["size"], 5)

    def test_sharing_only_files(self) -> None:
        """一个文件夹都不共享、只共享几个文件，也得能用。"""
        with tempfile.TemporaryDirectory() as folder:
            paths = []
            for name in ("a.txt", "b.txt"):
                path = os.path.join(folder, name)
                with open(path, "w", encoding="utf-8") as fp:
                    fp.write(name)
                paths.append(path)
            self.settings.share_items = paths
            self.settings.share_enabled = True
            self.assertEqual(
                [e["name"] for e in self.engine.share_entries()], ["a.txt", "b.txt"]
            )

    def test_legacy_share_dir_still_counts_as_one_item(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            self.settings.share_items = []
            self.settings.share_dir = folder
            self.settings.share_enabled = True
            self.assertEqual(self.engine.share_items(), [folder])

    def test_answer_list_request(self) -> None:
        self.online(ALICE)
        self.engine._on_share_list_request(ALICE)
        self.assertEqual(self.sent, [("ans", ALICE, 1)])

    def test_share_request_needs_online_peer(self) -> None:
        self.assertFalse(self.engine.request_share_list(ALICE))
        self.online(ALICE)
        self.assertTrue(self.engine.request_share_list(ALICE))
        # 1.6.1 起**两条通道一起问**（§2.84）：本版私有 0x7E + 原版 0x94。
        # 我们不知道对端是谁，对端只会认其中一条，另一条被当未知命令丢掉。
        self.assertEqual(
            self.sent, [("ask", ALICE), ("linx-ask", ALICE, "pub")]
        )

    def test_download_request_marks_pending(self) -> None:
        self.online(ALICE)
        self.assertTrue(self.engine.request_share_file(ALICE, "报告.pdf"))
        self.assertIn((ALICE, "报告.pdf"), self.engine._share_pending)
        self.assertEqual(self.sent, [("get", ALICE, "报告.pdf")])

    def test_download_inside_subdir_carries_the_path(self) -> None:
        """子目录里的文件按名字在共享根下找不到 —— 必须把路径一起发（1.6.5）。"""
        self.online(ALICE)
        os.makedirs(os.path.join(self.dir, "soft", "sub"))
        target = os.path.join(self.dir, "soft", "sub", "inner.txt")
        with open(target, "wb") as fh:
            fh.write(b"y")
        self.assertTrue(
            self.engine.request_share_file(ALICE, "inner.txt", "soft\\sub")
        )
        self.assertEqual(self.sent, [("get-dir", ALICE, "soft\\sub", "inner.txt")])
        # 服务端要按路径解析到那个文件，而不是在共享根下找 inner.txt
        self.assertEqual(
            self.engine.share_children("soft\\sub")[0]["name"], "inner.txt"
        )

    def test_get_in_subdir_is_answered_with_that_file(self) -> None:
        self.online(ALICE)
        os.makedirs(os.path.join(self.dir, "soft", "sub"))
        target = os.path.join(self.dir, "soft", "sub", "inner.txt")
        with open(target, "wb") as fh:
            fh.write(b"y")
        sent_files: list[tuple] = []
        self.engine.send_files = lambda ip, paths, text="": sent_files.append(
            (ip, list(paths))
        )
        self.engine._on_share_get(ALICE, "inner.txt", "soft\\sub")   # noqa: SLF001
        self.assertEqual(len(sent_files), 1, sent_files)
        self.assertEqual(os.path.realpath(sent_files[0][1][0]),
                         os.path.realpath(target))

    def test_get_with_subdir_path_still_refuses_traversal(self) -> None:
        """带路径的下载请求是新的攻击面 —— 逐段校验必须还在。"""
        self.online(ALICE)
        os.makedirs(os.path.join(self.dir, "soft", "sub"))
        sent_files: list[tuple] = []
        self.engine.send_files = lambda ip, paths, text="": sent_files.append(
            (ip, list(paths))
        )
        for bad in ("..", "..\\..", "soft\\..\\..", "\\Windows"):
            self.engine._on_share_get(ALICE, "win.ini", bad)   # noqa: SLF001
        self.assertEqual(sent_files, [], "路径越界一律不发")

    def test_download_request_rejects_offline(self) -> None:
        self.assertFalse(self.engine.request_share_file(ALICE, "报告.pdf"))
        self.assertFalse(self.engine.request_share_file(ALICE, ""))

    def test_original_download_marks_pending_too(self) -> None:
        """``0x93`` 那条腿同样要种"点过下载"的标记（§2.84）。

        原版收到请求会**主动发文件邀约**（push 模型）；没这个标记，邀约到达
        时会被当成普通文件摆进接收队列，用户刚点完下载还得再去点一次「接收」。
        """
        self.online(ALICE)
        self.assertTrue(self.engine.request_share_download(ALICE, 2, "15:57", "probe.txt"))
        self.assertIn((ALICE, "probe.txt"), self.engine._share_pending)
        self.assertEqual(self.sent, [("linx-get", ALICE, 2, "15:57")])

    def test_original_open_dir_needs_a_path(self) -> None:
        """``0x96`` 没有路径段就是空请求 —— 别发出去让对方拆个空串。"""
        self.online(ALICE)
        self.assertFalse(self.engine.request_share_open_dir(ALICE, 1, "15:57", ""))
        self.assertEqual(self.sent, [])
        self.assertTrue(self.engine.request_share_open_dir(ALICE, 1, "15:57", "subdir"))
        self.assertEqual(self.sent, [("linx-open", ALICE, 1, "15:57", "subdir")])

    def test_share_list_is_cached_and_announced(self) -> None:
        entries = [{"name": "报告.pdf", "size": 100, "mtime": 0, "dir": False}]
        self.engine._on_share_list(ALICE, entries)
        self.assertEqual(self.engine.share_list_of(ALICE), entries)
        self.assertIn("清单 192.168.1.11:1", self.logs)

    def test_get_outside_share_dir_is_refused(self) -> None:
        self.online(ALICE)
        self.engine._on_share_get(ALICE, "../x.txt")
        self.assertEqual(self.sent, [], "路径穿越必须被拒")
        self.assertTrue(any("不在共享目录" in line for line in self.logs))

    def test_get_when_share_disabled_is_refused(self) -> None:
        self.settings.share_enabled = False
        self.engine._on_share_get(ALICE, "报告.pdf")
        self.assertEqual(self.sent, [])
        self.assertTrue(any("共享没开" in line for line in self.logs))

    def test_clicked_download_is_not_auto_accepted(self) -> None:
        """★ 点过「下载」的文件**不许自动收**（1.6.4，用户点名要求）。

        "点击下载不要自动开始下载，要像对方发送文件过来一样提示，
        由我来选择接收、另存、拒收。" —— 所以这里必须走 ``file_offer``，
        跟普通文件邀约一模一样。
        """
        self.online(ALICE)
        accepted: list[tuple] = []
        self.engine.accept_files = lambda ip, atts, packet_no=0: accepted.append((ip, atts))
        offers: list[tuple] = []
        self.engine.callbacks.file_offer = lambda ip, atts, no: offers.append((ip, atts))

        atts = [Attachment(file_id=1, name="报告.pdf", size=100)]
        self.engine.request_share_file(ALICE, "报告.pdf")
        self.engine._on_file_offer(ALICE, atts, 7)
        self.assertEqual(accepted, [], "共享里点下载也不许替他收")
        self.assertEqual(len(offers), 1, "要摆进右侧接收区，等用户自己选")

    def test_pending_expires(self) -> None:
        """5 分钟没来就不算"你刚点的那一项"（只影响日志里那句提示）。"""
        self.online(ALICE)
        offers: list[tuple] = []
        self.engine.callbacks.file_offer = lambda ip, atts, no: offers.append((ip, atts))
        self.engine.request_share_file(ALICE, "报告.pdf")
        self.engine._share_pending[(ALICE, "报告.pdf")] = time.time() - 301
        self.engine._on_file_offer(
            ALICE, [Attachment(file_id=1, name="报告.pdf", size=100)], 9
        )
        self.assertEqual(len(offers), 1)
        self.assertNotIn((ALICE, "报告.pdf"), self.engine._share_pending)


# --------------------------------------------------------------------------
# 服务层：三条私有命令的收发形状
# --------------------------------------------------------------------------

class TestPrivateCommands(unittest.TestCase):
    def test_command_numbers_do_not_collide(self) -> None:
        """0x7C~0x7F 是本版自用，别和飞秋那三条撞（0x77/0x79/0x7A）。"""
        used = {
            int(Command.OPEN_YOU),
            int(Command.SENDINPUTING),
            int(Command.SENDINPUTEND),
            int(Command.SHAREGET),
            int(Command.SHARELISTREQ),
            int(Command.SHARELISTANS),
        }
        self.assertEqual(len(used), 6, "命令号不能重复")
        for cmd in (Command.SHAREGET, Command.SHARELISTREQ, Command.SHARELISTANS):
            self.assertTrue(0x7C <= int(cmd) <= 0x7F, hex(int(cmd)))

    def test_private_group_message_command_is_gone(self) -> None:
        """私有 0x7B 群聊已删除：群消息只走原版通道（组播 0x400023）。

        留这条反向断言，是为了防止哪天"顺手"把它加回来 —— 两条通道并存
        会让同一条群消息在群里出现两遍，而原因极难查。
        """
        self.assertFalse(hasattr(Command, "GROUPMSG"))
        self.assertNotIn(0x7B, {int(c) for c in Command})

    def test_service_exposes_safety_net(self) -> None:
        """`_fire` 要吃掉回调异常，否则界面 bug 会把 UDP 收包线程带崩。"""
        svc = LinxService(user_name="x", port=2425, host_name="h")
        calls: list[int] = []
        from unittest.mock import patch

        with patch("linx.net.service.log.exception") as recorded:
            svc._fire(lambda: 1 / 0)      # 不该抛出去（只记一条异常日志）
        self.assertTrue(recorded.called, "回调异常必须留下日志，否则完全静默")
        svc._fire(None)                   # 没注入回调也不该炸
        svc._fire(calls.append, 1)
        self.assertEqual(calls, [1])


# --------------------------------------------------------------------------
# 界面层
# --------------------------------------------------------------------------

class _FakeApp(QObject):
    messageReceived = Signal(object)
    messageUpdated = Signal(object)
    peersChanged = Signal()
    shareListChanged = Signal(str, list)
    shareError = Signal(str, str)
    groupsChanged = Signal()

    def __init__(self, engine: LinxEngine, settings: Settings) -> None:
        super().__init__()
        self.engine = engine
        self.settings = settings
        self.updated: list[dict] = []
        #: 1.9.17（§2.157）：群图片通道调用记录 + 可控结果。
        #: ``image_calls`` / ``text_calls`` 留着，专门用来断言"不许再降级单聊"。
        self.image_calls: list[tuple[str, str]] = []
        self.text_calls: list[tuple[str, str]] = []
        self.group_image_calls: list[tuple[str, str]] = []
        self.group_image_result = (1, [ALICE, BOB])

    def send_image(self, peer_ip: str, path: str) -> None:
        self.image_calls.append((peer_ip, path))

    def send_group_image(self, group_id: str, path: str):
        self.group_image_calls.append((group_id, path))
        return self.group_image_result

    def send_text(self, peer_ip: str, text: str) -> None:
        self.text_calls.append((peer_ip, text))

    def peer(self, ip):
        return self.engine.service.peers.get(ip)

    def is_online(self, ip: str) -> bool:
        return ip in self.engine.service.peers

    def update_settings(self, **kwargs) -> None:
        self.updated.append(kwargs)
        for key, value in kwargs.items():
            setattr(self.settings, key, value)


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


class _MemberPeer:
    def __init__(self, ip: str, name: str) -> None:
        self.ip = ip
        self.name = name
        self.host = ""
        self.login_name = ""
        self.group = ""


class _MemberApp:
    """给成员表用的最小 app：在线表与历史库**分开**，才能验证"离线的不列"。"""

    def __init__(self, online=(), offline=()) -> None:
        peers = list(online)
        hist = list(offline)

        class _Engine:
            self_ip = ""

            def __init__(self) -> None:
                #: 每次「发送加群邀请」都记一笔，测试据此断言"真的发了报文"
                self.invite_calls: list[tuple[str, list[str]]] = []
                #: 非 None 时 :meth:`invite_to_group` 返回它（模拟全发失败）
                self.invite_result = None

            def invite_to_group(self, group_id, ips):
                ips = list(ips)
                self.invite_calls.append((group_id, ips))
                if self.invite_result is not None:
                    return self.invite_result(ips)
                return len(ips), []

            def online_peers(self):
                return peers

            def get_peer(self, ip):
                return next((p for p in peers if p.ip == ip), None)

            def load_peers(self):
                return hist

        self.engine = _Engine()


class TestGroupWindow(_EngineCase):
    def setUp(self) -> None:
        super().setUp()
        _qapp()
        self.app = _FakeApp(self.engine, self.settings)

    def test_create_and_normalize_keep_the_notice(self) -> None:
        """★ 1.7.8：群公告 / 「允许搜索」要能存进群表、并且**存得回来**。

        官方说明（`docs/feiq18-official/30.txt`）里「新建群」对话框只有这三个
        字段；公告老数据没有 ⇒ 空串，不是"缺字段就把整条丢掉"。
        """
        group = groups_mod.create(
            self.engine.groups(), "研发组", notice="周三评审", searchable=True
        )
        self.assertEqual(group["notice"], "周三评审")
        self.assertTrue(group["searchable"])
        again = groups_mod.normalize([dict(group)])
        self.assertEqual(len(again), 1)
        self.assertEqual(again[0]["notice"], "周三评审")
        self.assertTrue(again[0]["searchable"])
        # 老数据（没有这两个键）也要能读
        old = groups_mod.normalize([{"id": "a1", "name": "老群"}])
        self.assertEqual(old[0]["notice"], "")
        self.assertFalse(old[0]["searchable"])

    def test_new_group_dialog_has_all_the_original_fields(self) -> None:
        """★ 1.7.9：「新建群」= 原版那 29 个控件的完整版（§2.85 实测）。

        判据不是"有群名和公告"，而是逐条对取证表：客户区 774x550、
        群号码只读且是 10 位十进制、群主/管理员**各一对**密码框、
        群简介与群公告是多行、成员表有 6 列 + 勾选列、四个批量按钮。
        """
        from linx.ui.group_panels import NewGroupDialog

        dlg = NewGroupDialog(self.app)
        self.addCleanup(dlg.deleteLater)
        self.assertEqual(dlg.windowTitle(), "新建群")
        self.assertEqual((dlg.width(), dlg.height()), (774, 550))
        # 群号码：只读 + 10 位十进制（原版每次随机，实测两次不同）
        self.assertTrue(dlg.no_edit.isReadOnly())
        self.assertRegex(dlg.no_edit.text(), r"^[1-9]\d{9}$")
        # 两对密码框
        for edit in (dlg.pwd_owner_edit, dlg.pwd_owner2_edit,
                     dlg.pwd_admin_edit, dlg.pwd_admin2_edit):
            self.assertEqual(edit.echoMode(), edit.echoMode().Password)
        # 多行 + 滚动条常显
        self.assertEqual(dlg.intro_edit.verticalScrollBarPolicy().name,
                         "ScrollBarAlwaysOn")
        # 成员表 6 列 + 勾选列
        self.assertEqual(dlg.table.columnCount(), 7)
        self.assertEqual(
            [dlg.table.horizontalHeaderItem(i).text() for i in range(1, 7)],
            ["用户名", "主机", "登录名", "组名", "自定义组名", "IP地址"],
        )
        dlg.name_edit.setText("研发组")
        dlg.notice_edit.setPlainText("周三评审，别迟到")
        dlg.intro_edit.setPlainText("做复写版的")
        dlg.searchable_check.setChecked(True)
        v = dlg.values()
        self.assertEqual(v["name"], "研发组")
        self.assertEqual(v["notice"], "周三评审，别迟到")
        self.assertEqual(v["intro"], "做复写版的")
        self.assertTrue(v["searchable"])

    def test_member_rows_lists_only_online_peers(self) -> None:
        """★ 1.7.10：成员表只列**当前在线**的人（§2.86）。

        原版两个对话框自己就在标题/注释里写着「正使用飞鸽…的不可见」；
        1.7.9 却把 ``history.load_peers()``（历史联系人，含离线）并了进来，
        用户打开「新建群」看到一屏过期的 `haha / DESKTOP-SG7APHV` 反复出现。
        """
        from linx.ui.group_panels import member_rows

        app_ = _MemberApp(
            online=[_MemberPeer("10.0.0.1", "在线的人")],
            offline=[_MemberPeer("10.0.0.9", "离线的人")],
        )
        self.assertEqual([r["ip"] for r in member_rows(app_)], ["10.0.0.1"])
        # 显式给 IP 时照给的来（管理群成员列既有成员用它）
        self.assertEqual(
            [r["ip"] for r in member_rows(app_, ["10.0.0.9", "10.0.0.1"])],
            ["10.0.0.9", "10.0.0.1"],
        )

    def test_manage_members_lists_online_users_not_only_members(self) -> None:
        """★ 1.7.10：「管理群成员」列的是**在线的人**，既有成员预勾选（§2.86）。

        表底下那行原版注释写着「正使用飞鸽…不可见」；如果这里只列既有成员，
        「向选择的用户发送加群邀请」就永远选不到新人 —— 按钮等于摆设。
        """
        from linx.ui.group_panels import ManageMembersDialog

        app_ = _MemberApp(
            online=[_MemberPeer("10.0.0.1", "老朋友"),
                    _MemberPeer("10.0.0.2", "新人")],
            offline=[_MemberPeer("10.0.0.9", "离线的人")],
        )
        group = groups_mod.create([], "群C", members=["10.0.0.1", "10.0.0.9"])
        dlg = ManageMembersDialog(app_, group)
        self.addCleanup(dlg.deleteLater)
        self.assertEqual(dlg.table.all_ips(), ["10.0.0.1", "10.0.0.2"])
        self.assertEqual(dlg.table.checked_ips(), ["10.0.0.1"])

    def test_invite_button_really_sends_an_invite(self) -> None:
        """★ 1.8.2：「发送加群邀请」**真的发报文**（原版 0xC5，§2.90）。

        2026-11-06 之前这里一个字节都不发、文案还写"已发送"，依据是"邀请由
        服务端受理"。那个前提已经推翻：原版没有服务端，邀请就是群主点对点
        把群资料发过去（§2.90）。所以现在必须同时做到三件事：
        报文发了、本地名单也记了、文案说的是真的。
        """
        from unittest import mock
        from linx.ui import group_panels as gd

        app_ = _MemberApp(
            online=[_MemberPeer("10.0.0.1", "老朋友"),
                    _MemberPeer("10.0.0.2", "新人")],
            offline=[],
        )
        group = groups_mod.create([], "群D", members=["10.0.0.1"])
        dlg = gd.ManageMembersDialog(app_, group)
        self.addCleanup(dlg.deleteLater)
        dlg.table.checked_ips = lambda: ["10.0.0.2"]      # 不依赖表格内部状态

        shown: list[str] = []

        class _Box:
            @staticmethod
            def information(*args, **kwargs):
                shown.append(args[2])

            @staticmethod
            def warning(*args, **kwargs):     # 失败分支也要能弹
                shown.append(args[2])

        with mock.patch.object(gd, "QMessageBox", _Box):
            dlg._invite()

        self.assertEqual(
            app_.engine.invite_calls, [(group["id"], ["10.0.0.2"])],
            "必须真的调引擎发邀请，不能只改本地名单",
        )
        self.assertIn("10.0.0.2", group["members"], "人还是该进本地名单")
        self.assertEqual(len(shown), 1)
        self.assertIn("已向 1 人发送加群邀请", shown[0])

    def test_invite_button_does_not_lie_when_nothing_was_sent(self) -> None:
        """★ 一条都没发出去时必须说实话 —— 不许报"已发送"。

        这条守的是"点了没反应，却弹了个成功框"这种最招人恨的情况。
        """
        from unittest import mock
        from linx.ui import group_panels as gd

        app_ = _MemberApp(online=[_MemberPeer("10.0.0.2", "新人")], offline=[])
        app_.engine.invite_result = lambda ips: (0, list(ips))
        group = groups_mod.create([], "群E")
        dlg = gd.ManageMembersDialog(app_, group)
        self.addCleanup(dlg.deleteLater)
        dlg.table.checked_ips = lambda: ["10.0.0.2"]

        shown: list[str] = []

        class _Box:
            @staticmethod
            def information(*args, **kwargs):
                shown.append(args[2])

            @staticmethod
            def warning(*args, **kwargs):
                shown.append(args[2])

        with mock.patch.object(gd, "QMessageBox", _Box):
            dlg._invite()

        self.assertEqual(len(shown), 1)
        self.assertNotIn("已向 1 人发送加群邀请", shown[0])
        self.assertIn("都没发出去", shown[0])

    def test_member_table_columns_do_not_overflow(self) -> None:
        """★ 1.7.10：列宽按**实际字体**算，不许出现横向滚动条（§2.86）。

        原版那套 72/96/60/56/88/95 是宋体 9pt 量的；微软雅黑 9pt 下光
        ``DESKTOP-SG7APHV`` 就要 115px，照抄 ⇒ 总和超视口、IP 被截成
        ``172.31.58.2``。判据分两档：

        * 给足宽度时，每列都装得下自己的内容（不许截断）；
        * 原版那个 483px 的窄表里，**任何情况都不许冒横向滚动条**
          （真放不下就让单元格出省略号，滚动条比省略号更误导人）。
        """
        from linx.ui.group_panels import MEMBER_COLUMNS, MemberTable

        table = MemberTable()
        self.addCleanup(table.deleteLater)
        worst = {"name": "deepos-haha", "host": "DESKTOP-SG7APHV", "login": "deepos",
                 "group": "", "custom": "我的好友", "ip": "192.168.134.12"}
        table.resize(900, 443)
        table.fill([worst] * 12)
        table.show()
        _qapp().processEvents()

        fm = table.fontMetrics()
        for i in range(1, table.columnCount()):
            need = max(fm.horizontalAdvance(table.item(0, i).text()),
                       fm.horizontalAdvance(MEMBER_COLUMNS[i - 1]))
            self.assertGreaterEqual(
                table.columnWidth(i), need,
                f"给足宽度时 {MEMBER_COLUMNS[i - 1]} 列仍装不下自己的内容",
            )

        # 压回原版那个 483px 的窄表：不许有横向滚动条
        table.resize(483, 443)
        table.fit_columns()
        _qapp().processEvents()
        self.assertEqual(table.horizontalScrollBar().maximum(), 0, "出现了横向滚动条")
        # 不折行：折了会把一条记录看成两条
        self.assertFalse(table.wordWrap())

    def test_member_buttons_are_wide_enough_for_their_text(self) -> None:
        """★ 1.7.10：「反向选择」不许被截成「向选」（§2.86）。

        原版这四颗是 62x20 紧排（宋体 9pt）；微软雅黑下 4 个汉字就要 ~62px，
        再加 QSS 的左右 padding 就放不下了。
        """
        from linx.ui.group_panels import ManageMembersDialog, NewGroupDialog

        group = groups_mod.create([], "群B")
        new_dlg = NewGroupDialog(self.app)
        self.addCleanup(new_dlg.deleteLater)
        man_dlg = ManageMembersDialog(self.app, group)
        self.addCleanup(man_dlg.deleteLater)
        for dlg in (new_dlg, man_dlg):
            for name in ("refresh_btn", "all_btn", "none_btn", "inv_btn"):
                btn = getattr(dlg, name)
                self.assertGreaterEqual(
                    btn.width(), btn.sizeHint().width(),
                    f"{type(dlg).__name__}.{name} 文字放不下：{btn.text()!r}",
                )
            # 整排不许冲出所在容器
            right = max(getattr(dlg, n).geometry().right()
                        for n in ("refresh_btn", "all_btn", "none_btn", "inv_btn"))
            self.assertLess(right, dlg.width(), "按钮排超出了窗口")

    def test_small_edits_fit_their_text(self) -> None:
        """★ 1.7.11：20px 高的输入框里，文字不许被上下削（§2.87）。

        全局 QSS 给 ``QLineEdit`` 设的是 ``padding: 5px 8px``：20 − 2(边框) − 10
        只剩 8px，而微软雅黑 9pt 的行高是 15px ⇒ 群号码的数字、群名称的字
        **上下各被削掉一截**（用户原话"群号码和群名称内容显示不全"）。
        判据：内容矩形的高度必须装得下字高。
        """
        from linx.ui.group_panels import (
            EditGroupDialog,
            IdentityDialog,
            NewGroupDialog,
        )
        from linx.ui.theme import ThemeState

        qapp = _qapp()
        old = qapp.styleSheet()
        qapp.setStyleSheet(ThemeState().qss())      # 没有全局 QSS 就测不出这个坑
        self.addCleanup(qapp.setStyleSheet, old)

        group = groups_mod.create([], "群D")
        cases = (
            (NewGroupDialog(self.app), ("no_edit", "name_edit", "pwd_owner_edit",
                                        "pwd_owner2_edit", "pwd_admin_edit",
                                        "pwd_admin2_edit", "intro_edit", "notice_edit")),
            (EditGroupDialog(group), ("name_edit", "owner_edit", "no_edit",
                                      "pwd_owner_edit", "pwd_owner2_edit",
                                      "modified_edit", "intro_edit", "notice_edit")),
            (IdentityDialog(group), ("pwd_edit",)),
        )
        for dlg, names in cases:
            self.addCleanup(dlg.deleteLater)
            # ★ 这几个是 QDialog（IdentityDialog 还是模态的）。show() 完不关，
            #   QApplication.activeModalWidget() 会一直挂着它，
            #   把后面别的测试文件「不许有模态窗口」的断言搞挂（测试间串扰）。
            self.addCleanup(dlg.close)
            dlg.show()
            qapp.processEvents()
            # 结构性判据：这几个窗必须挂上"小内边距"那条规则。
            # 只断言 contentsRect 不够 —— offscreen 平台根本不套 QSS 的 padding，
            # 把规则删掉它照样"通过"（踩过）。
            self.assertIn("padding: 0px 4px", dlg.styleSheet(),
                          f"{type(dlg).__name__} 没挂 SMALL_EDIT_QSS")
            for name in names:
                edit = getattr(dlg, name, None)
                if edit is None:
                    continue
                self.assertGreaterEqual(
                    edit.contentsRect().height(), edit.fontMetrics().height(),
                    f"{type(dlg).__name__}.{name} 里的文字被上下削掉了",
                )

    def test_new_group_reaches_the_main_window_without_restart(self) -> None:
        """★ 1.7.11：建完群，主界面群栏目要**立刻**多出这一行（§2.87）。

        ``_persist()`` 以前只调 ``app.update_settings(...)``，而主窗口的群列表只认
        ``groupsChanged`` 信号（``_reload_group_view``）。结果是群已经建进
        ``chat_groups``、群聊窗里也有一份，主界面却还只有
        「创建或搜索群(双击)」—— 用户看到的就是"点了确定毫无反应"。
        """
        from unittest.mock import patch

        from PySide6.QtWidgets import QDialog

        from linx.ui.group_chat import GroupChatWindow
        from linx.ui.group_panels import NewGroupDialog

        win = GroupChatWindow(self.app)
        self.addCleanup(win.deleteLater)
        fired: list[int] = []
        self.app.groupsChanged.connect(lambda: fired.append(1))

        def fake_exec(dlg):
            dlg.name_edit.setText("立刻可见")
            dlg.table.set_all(True)
            return QDialog.Accepted

        with patch.object(NewGroupDialog, "exec", fake_exec):
            win.new_group()

        self.assertTrue(fired, "没有发 groupsChanged，主界面不会刷新")
        self.assertIn(
            "立刻可见",
            [g["name"] for g in (self.settings.chat_groups or [])],
            "群表没落盘",
        )

    def test_edit_group_dialog_is_the_two_column_version(self) -> None:
        """「修改群资料」514x373 两栏，比新建多出群主/创建时间/修改人/修改时间。"""
        from linx.ui.group_panels import EditGroupDialog

        group = groups_mod.create([], "老群", notice="旧公告", owner="(7070FC074F17)")
        dlg = EditGroupDialog(group)
        self.addCleanup(dlg.deleteLater)
        self.assertEqual(dlg.windowTitle(), "修改群资料")
        self.assertEqual((dlg.width(), dlg.height()), (514, 373))
        self.assertEqual(dlg.owner_edit.text(), "(7070FC074F17)")
        self.assertTrue(dlg.created_edit.isReadOnly())
        self.assertEqual(dlg.name_edit.text(), "老群")
        dlg.name_edit.setText("新名")
        dlg.apply_to(group, "(7070FC074F17)")
        self.assertEqual(group["name"], "新名")
        self.assertTrue(group["modified_at"], "改完要盖修改时间")

    def test_identity_dialog_defaults_to_member(self) -> None:
        """原版标题问的是群主/管理员密码，单选钮却默认停在**成员**上。"""
        from linx.ui.group_panels import IdentityDialog

        group = groups_mod.create([], "群A", pwd_owner="a", pwd_admin="b")
        dlg = IdentityDialog(group)
        self.addCleanup(dlg.deleteLater)
        self.assertEqual(dlg.identity(), groups_mod.IDENTITY_MEMBER)
        dlg.radios[groups_mod.IDENTITY_OWNER].setChecked(True)
        self.assertEqual(dlg.identity(), groups_mod.IDENTITY_OWNER)
        # 选群主只比对群主密码，选管理员只比对管理员密码
        self.assertTrue(groups_mod.identity_ok(group, "owner", "a"))
        self.assertFalse(groups_mod.identity_ok(group, "owner", "b"))
        self.assertTrue(groups_mod.identity_ok(group, "admin", "b"))
        self.assertFalse(groups_mod.identity_ok(group, "admin", "a"))
        # 成员不需要密码；群主和管理员不能改资料
        self.assertTrue(groups_mod.identity_ok(group, "member", ""))
        self.assertTrue(groups_mod.can_edit_profile(group, "owner"))
        self.assertFalse(groups_mod.can_edit_profile(group, "member"))

    def test_new_group_refuses_empty_name_with_the_original_wording(self) -> None:
        """空群名 → 原版那句 ``您还没有输入群名称。``（字符串表 17400 行，连句号抄）。"""
        from unittest.mock import patch

        from PySide6.QtWidgets import QDialog

        from linx.ui.group_panels import NewGroupDialog

        dlg = NewGroupDialog(self.app)
        self.addCleanup(dlg.deleteLater)
        dlg.name_edit.setText("   ")
        with patch("linx.ui.group_panels.QMessageBox.warning") as warn:
            dlg._on_ok()   # noqa: SLF001
        self.assertTrue(warn.called)
        self.assertEqual(warn.call_args[0][2], "您还没有输入群名称。")
        self.assertEqual(dlg.result(), QDialog.Rejected, "名字为空不许当成确定了")

    def test_new_group_does_not_pop_the_member_dialog(self) -> None:
        """★ 建完群**不许**立刻弹「成员」框 —— 原版那个对话框自己就带成员表。"""
        from unittest.mock import patch

        from PySide6.QtWidgets import QDialog

        from linx.ui.group_chat import GroupChatWindow

        win = GroupChatWindow(self.app)
        self.addCleanup(win.deleteLater)
        with patch("linx.ui.group_chat.NewGroupDialog") as dlg_cls, patch.object(
            win, "edit_members"
        ) as members:
            dlg_cls.return_value.exec.return_value = QDialog.Accepted
            dlg_cls.return_value.values.return_value = {
                "no": "1143121437",
                "name": "研发组",
                "notice": "周三评审",
                "intro": "",
                "searchable": True,
                "pwd_owner": "",
                "pwd_admin": "",
                "members": [],
            }
            win.new_group()
        self.assertFalse(members.called, "建群不该自动弹成员框")
        last = self.engine.groups()[-1]
        self.assertEqual(last["name"], "研发组")
        self.assertEqual(last["notice"], "周三评审")
        self.assertTrue(last["searchable"])
        self.assertEqual(last["no"], "1143121437", "群号码要用对话框里那个")

    def test_group_menu_follows_the_original_items(self) -> None:
        """★ 1.7.8：群列表右键菜单照原版菜单资源 326 的项名与顺序。

        原版的项（dump 自 `feiq.exe` 菜单 326）：发群组消息 / 给群组成员发送文件 /
        修改群组资料 / 成员管理 / 群消息设置（子菜单）/ 退出该群，中间补
        「群文件共享…」。★ 1.8.7 按用户要求删掉「发布新日志… / 群分享日志…」
        两项（群日志功能整套不要），菜单里也不再挂"没实现"的置灰提示。
        """
        from linx.ui.group_chat import GroupChatWindow

        group = groups_mod.create(self.engine.groups(), "研发组", [ALICE])
        win = GroupChatWindow(self.app, group["id"])
        self.addCleanup(win.deleteLater)
        texts = [
            a.text() for a in win._build_group_menu().actions()   # noqa: SLF001
            if not a.isSeparator()
        ]
        self.assertEqual(
            texts,
            [
                "发群组消息",
                "给群组成员发送文件…",
                "修改群组资料…",
                "成员管理…",
                "群消息设置",
                "群文件共享…",
                "退出该群",
            ],
        )

    def test_leave_group_removes_it(self) -> None:
        """「退出该群」= 本地群表里去掉它（我们没有服务器可退）。"""
        from unittest.mock import patch

        from PySide6.QtWidgets import QMessageBox

        from linx.ui.group_chat import GroupChatWindow

        group = groups_mod.create(self.engine.groups(), "研发组", [ALICE])
        win = GroupChatWindow(self.app, group["id"])
        self.addCleanup(win.deleteLater)
        with patch(
            "linx.ui.group_chat.QMessageBox.question",
            return_value=QMessageBox.Yes,
        ):
            win.leave_group()
        self.assertEqual(self.engine.groups(), [])
        self.assertIn("还没有群", win.title_label.text())

    def test_new_group_persists_through_app(self) -> None:
        from linx.ui.group_chat import GroupChatWindow

        win = GroupChatWindow(self.app)
        self.addCleanup(win.deleteLater)
        group = groups_mod.create(self.engine.groups(), "研发组", [ALICE])
        win._persist()
        self.assertTrue(self.app.updated, "群表必须经 update_settings 落盘")
        self.assertEqual(self.app.updated[-1]["chat_groups"][0]["id"], group["id"])

    def test_window_lists_groups_and_sends(self) -> None:
        from linx.ui.group_chat import GroupChatWindow

        group = self.make_group(members=(ALICE, BOB))
        self.online(ALICE)
        win = GroupChatWindow(self.app, group["id"])
        self.addCleanup(win.deleteLater)
        self.assertEqual(win.group_list.count(), 1)
        self.assertIn("研发组", win.group_list.item(0).text())
        self.assertIn("在线 1", win.title_label.text())

        win.input_edit.setPlainText("开会了")
        win.send_current()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], "grp")
        self.assertEqual(self.sent[0][1], WIRE_GID)
        self.assertEqual(self.sent[0][3], "开会了")
        self.assertEqual(win.input_edit.toPlainText(), "", "发完要清空输入框")
        self.assertIn("已发送到群", win.status_label.text())

    def test_group_without_wire_gid_says_so(self) -> None:
        """没有群标识的群点了发送 —— 界面上必须写出"没发出去"。

        1.8.2 起 ``create()`` 会自动补标识，所以先手动清空（模拟老配置）。
        """
        from linx.ui.group_chat import GroupChatWindow

        group = groups_mod.create(self.engine.groups(), "研发组", [ALICE])
        group["wire_gid"] = ""
        win = GroupChatWindow(self.app, group["id"])
        self.addCleanup(win.deleteLater)
        win.input_edit.setPlainText("开会了")
        win.send_current()
        self.assertIn("没发出去", win.status_label.text())
        self.assertEqual(self.sent, [])

    def test_incoming_message_is_rendered(self) -> None:
        from linx.ui.group_chat import GroupChatWindow
        from linx.ui.message_view import message_head

        group = self.make_group(members=(ALICE,))
        win = GroupChatWindow(self.app, group["id"])
        self.addCleanup(win.deleteLater)
        self.wire_in(WIRE_GID, "你好")
        rows = self.engine.history.recent_messages(
            groups_mod.group_session_id(group["id"])
        )
        win._on_message(rows[0])
        text = win.message_view.toPlainText()
        # ★ 消息头必须是**发言人**。以前取的是 peer_name（= 群名），
        #   同一秒里几个人说话全长得一样，分不清谁说的。
        head = message_head(rows[0], "研发组")
        self.assertTrue(head.startswith("张三"), head)
        self.assertNotIn("研发组", head)
        # ★ 1.8.7：界面按原版渲染 ``HOST(NICK)(MAC对话) 时间``，短名字那行
        #   只用于纯文本/导出，所以这里改成核对界面上的长头与「对话」链接。
        self.assertIn("张三(", text)
        self.assertNotIn("DESKTOP-", text, "发言人串不该带机器名（§2.226）")
        self.assertIn("对话", text)
        self.assertIn("你好", text)
        self.assertNotIn("张三: 你好", text, "名字已经在消息头上，正文别再报一遍")

    def test_two_speakers_in_the_same_second_are_told_apart(self) -> None:
        """同一秒两条群消息，消息头必须不一样 —— 这是这次改动的全部理由。"""
        from linx.ui.message_view import message_head

        group = self.make_group(members=(ALICE, BOB))
        sid = groups_mod.group_session_id(group["id"])
        self.wire_in(WIRE_GID, "收到", seq=11)
        self.wire_in(WIRE_GID, "+1", sender="李四", seq=12, ip=BOB)
        first, second = self.engine.history.recent_messages(sid)[-2:]
        first.timestamp = second.timestamp = 1793000000.0
        self.assertNotEqual(
            message_head(first, "研发组"), message_head(second, "研发组")
        )

    def test_outgoing_group_message_head_is_me(self) -> None:
        from linx.ui.message_view import message_head

        group = self.make_group(members=(ALICE,))
        self.engine.send_group_message(group["id"], "开会了")
        msg = self.engine.history.recent_messages(
            groups_mod.group_session_id(group["id"])
        )[-1]
        self.assertEqual(msg.text, "开会了", "自己发的正文不该带前缀")
        self.assertTrue(message_head(msg, "研发组").startswith("我"))

    def test_history_is_replayed_into_the_window(self) -> None:
        """★ 1.9.6（§2.145）改了默认：**开群窗留白**，历史要显式要。

        用户原话：`打开对话框或者群窗口，不要显示最后的消息，要显示空白`。
        所以这里先断言"开窗是空的"，再显式 ``load_history()`` 证明历史确实在
        ``grp:`` 会话里（留白 ≠ 丢记录）。
        """
        from linx.ui.group_chat import GroupChatWindow

        group = self.make_group(members=(ALICE,))
        self.wire_in(WIRE_GID, "昨天的消息")
        win = GroupChatWindow(self.app, group["id"])
        self.addCleanup(win.deleteLater)

        self.assertNotIn("昨天的消息", win.message_view.toPlainText(),
                         "开群窗必须留白")
        win.load_history()
        self.assertIn("昨天的消息", win.message_view.toPlainText(),
                      "历史存在 grp: 会话里，显式加载要能取回")


class TestShareWindow(_EngineCase):
    """共享窗（1.6.1 按原版重做：**一张聚合表** + 六列 + 六颗按钮，§2.84）。"""

    def setUp(self) -> None:
        super().setUp()
        _qapp()
        self.app = _FakeApp(self.engine, self.settings)
        self.online(ALICE, BOB)

    def _window(self):
        from linx.ui.share_window import ShareWindow

        win = ShareWindow(self.app)
        self.addCleanup(win.deleteLater)
        return win

    def _feed(self, ip: str, entries: list) -> None:
        """模拟"对端回了清单" —— 走引擎的真实归并路径再发信号。"""
        self.engine._merge_share_entries(ip, entries)   # noqa: SLF001
        self.app.shareListChanged.emit(ip, self.engine.share_list_of(ip))

    @staticmethod
    def _row_of(win, name: str) -> int:
        """按名字找行号 —— 表是排过序的，喂进去的顺序不等于行号。"""
        for row in range(win.table.rowCount()):
            item = win.table.item(row, 0)
            if item is not None and str(item.data(Qt.UserRole)) == name:
                return row
        raise AssertionError(f"表里没有 {name}")

    def _click_row(self, win, ip: str, name: str) -> None:
        """选中某一行的 ``(ip, 名字)`` —— 「输入密码…」按选中行判"输给谁"。"""
        row = self._row_of(win, name)
        win.table.selectRow(row)
        item = win.table.item(row, 0)
        assert str(item.data(Qt.UserRole + 1)) == ip, "这一行不是那个人的"

    # ---- ★ 1.9.0：从聊天窗进来的那份**只服务一个人**（用户 2026-11-19）----

    def _peer_window(self, ip: str):
        from linx.ui.share_window import ShareWindow

        win = ShareWindow(self.app, peer_ip=ip)
        self.addCleanup(win.deleteLater)
        return win

    def test_peer_window_lists_only_the_other_side(self) -> None:
        """只列对方 —— **本机那几行一条都不许出现**。

        用户原话："通过聊天窗口打开的共享窗应该是右边那种，不要显示本机共享的，
        只显示对方的，也就是不要和通过主界面打开的共享窗一样"。
        以前复用同一个聚合窗、只是把那个人的行选中，所以自己共享的 ``soft``
        和对方的东西摆在同一张表里。
        """
        self._make_my_share()          # 本机确实有共享，才试得出来
        self._feed(ALICE, [{"name": "a.txt", "size": 1, "mtime": 0, "dir": False}])
        self._feed(BOB, [{"name": "b.txt", "size": 1, "mtime": 0, "dir": False}])
        win = self._peer_window(ALICE)
        names = [win.table.item(r, 0).text() for r in range(win.table.rowCount())]
        self.assertEqual(names, ["a.txt"], "只该有对方的条目")
        self.assertNotIn("b.txt", names, "别人的也不该混进来")
        self.assertNotIn("soft", [n.rstrip("/") for n in names], "本机的 soft 不许出现")

    def test_peer_window_hides_source_column_and_mine_button(self) -> None:
        """原版那个「文件共享」窗：**「来自于」列还在，但列头和内容都是空的**。

        ★ 1.9.2（§2.137）：对着用户给的原版截图量的 —— 表格白底区右边那条
        x=516..564 的 50px 空列**是真的一条列**（x=515 处有竖网格线、
        整列 0 个暗像素），不是"没有列、留白"。所以判据从"隐藏第 6 列"
        改成"第 6 列还在、表头空、单元格空、宽 50"。
        """
        from linx.ui.share_window import _COLUMN_WIDTHS_PEER

        self._feed(ALICE, [{"name": "a.txt", "size": 1, "mtime": 0, "dir": False}])
        win = self._peer_window(ALICE)
        self.assertEqual(win.windowTitle(), "文件共享")
        self.assertFalse(win.table.isColumnHidden(5), "列要留着（原版那条空列还在）")
        self.assertEqual(
            win.table.horizontalHeaderItem(5).text(), "", "表头是空的"
        )
        # 第 6 列是那条 50px 左右的空列 —— 但它**设成 Stretch**（吃掉视口
        # 剩余宽度，纵向滚动条出现时自动让位），所以这里判模式不判定值。
        self.assertEqual(
            win.table.horizontalHeader().sectionResizeMode(5),
            QHeaderView.Stretch,
            "第 6 列（空列）交给伸缩",
        )
        self.assertFalse(win.mine_btn.isVisible(), "这颗是聚合窗的")
        self.assertFalse(win.mine_btn.isVisibleTo(win))
        self.assertTrue(win.download_exit_btn.isVisibleTo(win), "原版有「下载并退出」")
        self.assertFalse(win.pwd_btn.isVisibleTo(win), "原版那扇窗没有「输入密码…」")
        self.assertFalse(win.status.isVisibleTo(win), "原版没有常驻状态行")

    def test_columns_are_resizable_with_a_content_scrollbar(self) -> None:
        """★ 列宽可拖；表宽不够时底部出横向滚动条（用户 2026-11-19 点名）。

        以前名称列是 ``Stretch``：它会把宽度全吃掉，用户拉宽别的列也永远
        顶不到边界，滚动条永远不出来。
        """
        from linx.ui.share_window import COLUMNS

        win = self._window()
        header = win.table.horizontalHeader()
        modes = [header.sectionResizeMode(i) for i in range(len(COLUMNS))]
        self.assertEqual(modes, [QHeaderView.Interactive] * len(COLUMNS))
        self.assertFalse(header.stretchLastSection())
        self.assertEqual(
            win.table.horizontalScrollBarPolicy(), Qt.ScrollBarAsNeeded
        )

    def test_peer_window_layout_matches_the_original_screenshot(self) -> None:
        """列宽 / 按钮排 / 网格线 —— 逐条对着用户那张原版截图（§2.137）。

        量法见 ``share_window._COLUMN_WIDTHS_PEER`` 上面那段注释：截图 573×426、
        表格白底区 x=12..564（553 宽）、竖线在 183/243/334/455/515 ⇒ 六列
        **171/60/91/121/60/50**，底部 6 颗按钮、高 21、摊开摆满整行。
        """
        from linx.ui.share_window import _COLUMN_WIDTHS_PEER

        self._feed(ALICE, [{"name": "a.txt", "size": 1, "mtime": 0, "dir": False}])
        win = self._peer_window(ALICE)
        win.show()
        try:
            QTest.qWait(200)
            header = win.table.horizontalHeader()
            widths = [header.sectionSize(i) for i in range(6)]
            # 前五列是**实测定值**；第 6 列是"伸缩的空列"（吃掉纵向滚动条
            # 占掉的那 15px，见 share_window 里 stretchLastSection 那段注释）
            self.assertEqual(widths[:5], [171, 60, 91, 121, 60],
                             f"前五列宽必须照原版截图；实际 {widths}")
            self.assertEqual(
                header.sectionResizeMode(5), QHeaderView.Stretch,
                "第 6 列（空列）负责伸缩 —— 纵向滚动条出现时由它让位；"
                "⚠️ 不能用 setStretchLastSection，它会把 Stretch 模式顶掉"
                "（实测那样第 6 列固定成 100，横向滚动条必现）",
            )
            self.assertFalse(header.stretchLastSection(),
                             "聚合窗那条「补满」逻辑别漏到单对端窗来")
            self.assertLessEqual(
                abs(sum(widths) - win.table.viewport().width()), 2,
                f"六列合计要铺满视口；合计 {sum(widths)} "
                f"视口 {win.table.viewport().width()}",
            )
            self.assertEqual(win.table.width(), 553, "表格宽度 = 553（原版那一整条）")
            self.assertFalse(
                win.table.horizontalScrollBar().isVisible(),
                "刚好放得下时**不许**挂滚动条",
            )
            visible = [b.text() for b in (
                win.select_all_btn, win.select_none_btn, win.refresh_btn,
                win.get_btn, win.download_exit_btn, win.close_btn,
            ) if b.isVisibleTo(win)]
            self.assertEqual(visible,
                             ["全选", "全不选", "刷新", "下载", "下载并退出", "退出"])
            for button in (win.select_all_btn, win.close_btn):
                self.assertEqual(button.height(), 21, "按钮高 21（原版实测）")
        finally:
            win.close()
            win.deleteLater()

    def test_peer_window_draws_gridlines(self) -> None:
        """★ 网格线：横的一路画到底、竖的贴在列边界上（用户 2026-11-19 点名）。

        为什么不用 ``setShowGrid(True)``：皮肤 QSS 给 item 画背景，Qt 画的
        网格线被整片盖住 —— ``showGrid()`` 明明是 True，取样却等于底色。
        所以改成 :class:`ShareTable` 自己在 ``paintEvent`` 里补线。
        """
        from PySide6.QtCore import QPoint

        win = self._peer_window(ALICE)
        win.show()
        try:
            QTest.qWait(200)
            self.assertFalse(win.table.showGrid(), "Qt 那套网格关掉，自己画")
            image = win.table.grab().toImage()
            left = win.table.viewport().mapTo(
                win.table, QPoint(0, 0)).x()
            top = win.table.viewport().mapTo(win.table, QPoint(0, 0)).y()

            def pixel(x: int, y: int) -> tuple:
                color = image.pixel(x, y)
                return ((color >> 16) & 0xFF, (color >> 8) & 0xFF, color & 0xFF)

            background = pixel(left + 20, top + 4)
            # 第一条横线：第 1 行底边
            line = pixel(left + 20, top + 17 - 1)
            self.assertNotEqual(line, background, "行分隔线没画出来")
            # 第 12 格（数据之外的空白区）照样有线
            deep = pixel(left + 20, top + 17 * 12 - 1)
            self.assertNotEqual(deep, background, "空白区也要有线（原版一路到底）")
            # 第 0 列右边界 = 171-1
            vertical = pixel(left + 171 - 1, top + 4)
            self.assertNotEqual(vertical, background, "列分隔线没画出来")
        finally:
            win.close()
            win.deleteLater()

    def test_peer_window_refresh_asks_only_that_peer(self) -> None:
        """单对端模式「刷新」只问一个人 —— 别人那份清单本来也不显示。"""
        asked: list[str] = []
        self.engine.request_share_list = (          # type: ignore[method-assign]
            lambda ip, **kw: asked.append(ip) or True
        )
        win = self._peer_window(ALICE)
        asked.clear()
        win.refresh()
        self.assertEqual(asked, [ALICE])

    def test_aggregate_window_still_shows_local_and_six_columns(self) -> None:
        """主界面那份**不许跟着变**：本机排最前、六列都在。"""
        mine = self._make_my_share()
        self._feed(ALICE, [{"name": "a.txt", "size": 1, "mtime": 0, "dir": False}])
        win = self._window()
        self.assertFalse(win.table.isColumnHidden(5))
        self.assertTrue(win.mine_btn.isVisibleTo(win))
        names = [win.table.item(r, 0).text() for r in range(win.table.rowCount())]
        self.assertEqual(names[0], os.path.basename(mine))
        self.assertIn("a.txt", names)

    # ---- 表头 / 按钮文案：一个字都不能差（用户拿原版逐字比）----


    def test_columns_are_the_original_six(self) -> None:
        from linx.ui.share_window import COLUMNS

        self.assertEqual(
            list(COLUMNS),
            ["名称(可双击打开目录)", "类型", "大小", "修改时间", "下载次数", "来自于"],
        )
        win = self._window()
        self.assertEqual(
            [win.table.horizontalHeaderItem(i).text() for i in range(6)],
            list(COLUMNS),
        )

    def test_buttons_are_the_original_six(self) -> None:
        win = self._window()
        texts = [
            win.select_all_btn.text(),
            win.select_none_btn.text(),
            win.refresh_btn.text(),
            win.get_btn.text(),
            win.mine_btn.text(),
            win.close_btn.text(),
        ]
        # 「退出」不是「关闭」—— 原版 exe 里那颗按钮就叫退出（0x1145680 一带）
        self.assertEqual(
            texts, ["全选", "全不选", "刷新", "下载", "设置我的共享文件", "退出"]
        )

    def test_window_title_is_the_original_long_one(self) -> None:
        from linx.ui.share_window import TITLE

        self.assertTrue(TITLE.startswith("所有无密码保护的共享文件("))
        self.assertIn("聊天对话框中的共享文件按钮", TITLE)
        self.assertEqual(self._window().windowTitle(), TITLE)

    # ---- 聚合 ----

    def test_refresh_asks_every_online_peer_on_all_channels(self) -> None:
        """刷新要问**三条**：本版 `0x7E` + 原版 `0x94`（公开）+ 原版 `0x90`（要密码）。

        ★ 第三条是 1.6.8 补的：对方设了密码时，只有 `0x90` 会回
        `Error:Input Password!`，界面才**有由头**弹密码框；不发它，用户就永远
        没有"输密码"的时机（用户实测报的正是这个，§2.85 ⑫）。
        """
        win = self._window()
        win.refresh()
        asked = [item for item in self.sent if item[0] in ("ask", "linx-ask")]
        self.assertEqual(
            sorted(asked),
            sorted([("ask", ALICE), ("ask", BOB),
                    ("linx-ask", ALICE, "pub"), ("linx-ask", BOB, "pub"),
                    ("linx-ask", ALICE, "pwd"), ("linx-ask", BOB, "pwd")]),
        )

    def test_table_aggregates_all_peers(self) -> None:
        win = self._window()
        self._feed(ALICE, [{"name": "报告.pdf", "size": 2048, "mtime": 0, "dir": False}])
        self._feed(BOB, [{"name": "software", "size": 275331439, "mtime": 0, "dir": True}])
        self.assertEqual(win.table.rowCount(), 2, "原版那张表是所有在线用户的合集")
        names = sorted(win.table.item(r, 0).text() for r in range(win.table.rowCount()))
        self.assertEqual(names, ["software", "报告.pdf"])

    def test_row_shows_type_size_time_and_peer(self) -> None:
        win = self._window()
        self._feed(
            ALICE,
            [{"name": "software", "size": 275331439,
              "mtime": 1761243676, "dir": True, "downloads": 0}],
        )
        self.assertEqual(win.table.item(0, 1).text(), "目录")
        # 原版那一列是 40KB 这种写法（整数 KB 向上取整、无空格，§2.133）
        self.assertEqual(win.table.item(0, 2).text(), "262.6MB")
        self.assertEqual(win.table.item(0, 4).text(), "0")
        # 「来自于」是原版四段 `显示名(主机名)IP(昵称)`（§2.133）；这条 Peer 没主机名，
        # 所以只剩 显示名 + IP + (昵称) 三段拼在一起。
        self.assertEqual(
            win.table.item(0, 5).text(),
            "用户11192.168.1.11(用户11)",
        )

    def test_same_name_from_both_channels_is_not_duplicated(self) -> None:
        win = self._window()
        entry = {"name": "报告.pdf", "size": 1, "mtime": 0, "dir": False}
        self._feed(ALICE, [dict(entry)])
        self._feed(ALICE, [dict(entry)])
        self.assertEqual(win.table.rowCount(), 1, "两条通道会重复报同一批文件，必须按名字归并")

    # ---- 选择 / 下载 ----

    def test_select_all_and_none(self) -> None:
        win = self._window()
        self._feed(ALICE, [{"name": "a.txt", "size": 1, "mtime": 0, "dir": False}])
        win.select_all()
        self.assertTrue(win.get_btn.isEnabled())
        win.select_none()
        self.assertFalse(win.get_btn.isEnabled())

    def test_download_without_selection_uses_original_wording(self) -> None:
        win = self._window()
        win.download_selected()
        # 原版原文：您还没有选择要下载的文件呢
        self.assertEqual(win.status.text(), "您还没有选择要下载的文件呢")

    def test_download_selected_asks_peer(self) -> None:
        win = self._window()
        self._feed(ALICE, [{"name": "报告.pdf", "size": 2048, "mtime": 0, "dir": False}])
        win.table.selectRow(0)
        win.download_selected()
        self.assertIn(("get", ALICE, "报告.pdf"), self.sent)
        # 不能再许愿"自动收下" —— 现在要写清楚是**等用户确认**
        self.assertIn("提示你确认接收", win.status.text())
        self.assertNotIn("自动收下", win.status.text())

    def test_original_entry_download_sends_0x93(self) -> None:
        """原版通道的条目走 ``0x93``（不是本版的 ``0x7C``），§2.84。

        载荷里的序号和时间必须来自**对端给的那一条**：序号错位时原版靠时间
        补救，两个都给才靠得住。
        """
        stamp = 1793000000.0
        hhmm = time.strftime("%H:%M", time.localtime(stamp))
        win = self._window()
        self._feed(ALICE, [{"name": "software", "size": 1, "mtime": stamp,
                            "dir": False, "source": "orig", "index": 7}])
        win.table.selectRow(0)
        win.download_selected()
        self.assertIn(("linx-get", ALICE, 7, hhmm), self.sent)
        self.assertNotIn("get", [item[0] for item in self.sent],
                         "原版通道不能走本版的 0x7C")
        self.assertIn("提示你确认接收", win.status.text())

    # ---- 本机自己的共享也要看得见（用户点名要求）----

    def _make_my_share(self) -> str:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        os.makedirs(os.path.join(tmp.name, "soft_sub"))
        with open(os.path.join(tmp.name, "mine.txt"), "w", encoding="utf-8") as fp:
            fp.write("x")
        self.settings.share_dir = tmp.name
        self.settings.share_enabled = True
        return tmp.name

    def test_my_own_share_is_one_folder_row(self) -> None:
        """★ 本机共享也是**一条目录**，和别人看到的一模一样（1.6.5）。

        用户原话："我共享了 d:\\soft 文件夹，那么其他人看到的共享就应该只是
        soft 文件夹，双击进去可以看明细……包括我自己看到的也要求一样。"
        之前摊成一层是错的。
        """
        mine = self._make_my_share()
        win = self._window()
        self._feed(ALICE, [{"name": "a.txt", "size": 1, "mtime": 0, "dir": False}])
        names = [
            win.table.item(row, 0).text() for row in range(win.table.rowCount())
        ]
        self.assertEqual(names[0], os.path.basename(mine), "本机那一条排最前，且不带斜杠")
        self.assertNotIn("mine.txt", names, "根清单里不许摊开内容")
        self.assertNotIn("soft_sub", names, "子目录也一样不摊开")
        self.assertIn("本机", win.table.item(0, 5).text())
        self.assertIn("a.txt", names, "别人的也要在")

    def test_double_click_my_folder_shows_its_contents(self) -> None:
        """双击本机那条目录 → 表里换成里面的明细（第一行是 ``..``）。"""
        mine = self._make_my_share()
        base = os.path.basename(mine)
        win = self._window()
        win._on_double_click(win.table.item(self._row_of(win, base), 0))   # noqa: SLF001
        names = sorted(
            win.table.item(row, 0).text() for row in range(win.table.rowCount())
        )
        self.assertEqual(names, ["..", "mine.txt", "soft_sub"])
        self.assertIn(base, win.path_label.text(), "位置栏要显示进到哪一层了")
        win.go_up()
        names = [win.table.item(r, 0).text() for r in range(win.table.rowCount())]
        self.assertEqual(names, [base], "回到根清单，只剩那一条目录")

    def test_double_click_my_file_opens_it_in_explorer(self) -> None:
        """本机共享里的**文件**双击 = 在资源管理器里打开（不是下载，自己不用下）。"""
        from unittest.mock import patch

        mine = self._make_my_share()
        base = os.path.basename(mine)
        win = self._window()
        win._on_double_click(win.table.item(self._row_of(win, base), 0))   # noqa: SLF001
        with patch(
            "linx.ui.share_window.QDesktopServices.openUrl", return_value=True
        ) as opener:
            win._on_double_click(   # noqa: SLF001
                win.table.item(self._row_of(win, "mine.txt"), 0)
            )
        self.assertTrue(opener.called, "双击自己的文件要在资源管理器里打开")
        self.assertEqual(
            [item for item in self.sent if item[0] in ("get", "linx-get")], [],
            "自己的文件不该发下载请求",
        )

    def test_local_row_download_says_it_is_mine(self) -> None:
        """选了自己共享的再点「下载」—— 别真去发请求，也别装作在下载。"""
        mine = self._make_my_share()
        win = self._window()
        # 文件在共享目录**里面**那一层，先双击进去
        win._on_double_click(   # noqa: SLF001
            win.table.item(self._row_of(win, os.path.basename(mine)), 0)
        )
        win.table.selectRow(self._row_of(win, "mine.txt"))
        win.download_selected()
        self.assertEqual(
            [item for item in self.sent if item[0] in ("get", "linx-get")], []
        )
        self.assertIn("自己共享的", win.status.text())

    def test_own_entry_download_still_uses_0x7c(self) -> None:
        """本版通道的条目不能被改成 0x93 —— 两条腿按 source 分流。"""
        win = self._window()
        self._feed(ALICE, [{"name": "报告.pdf", "size": 1, "mtime": 0,
                            "dir": False, "source": "linx"}])
        win.table.selectRow(0)
        win.download_selected()
        self.assertIn(("get", ALICE, "报告.pdf"), self.sent)
        self.assertNotIn("linx-get", [item[0] for item in self.sent])

    def test_double_click_original_dir_asks_to_open_it(self) -> None:
        """双击原版的目录行 → ``0x96``，并清掉旧条目（等于"进目录"）。"""
        stamp = 1793000000.0
        hhmm = time.strftime("%H:%M", time.localtime(stamp))
        win = self._window()
        self._feed(ALICE, [
            {"name": "subdir", "size": 0, "mtime": stamp, "dir": True,
             "source": "orig", "index": 1},
            {"name": "probe.txt", "size": 1920, "mtime": stamp, "dir": False,
             "source": "orig", "index": 0},
        ])
        # ★ 表是按 (来自于, 名称) 排过序的，不能按"喂进去的顺序"取行号
        row = self._row_of(win, "subdir")
        win._on_double_click(win.table.item(row, 0))   # noqa: SLF001
        self.assertIn(("linx-open", ALICE, 1, hhmm, "subdir"), self.sent)
        self.assertEqual(self.engine.share_list_of(ALICE), [],
                         "展开目录前要清掉旧条目，否则两层的文件会混在一张表里")
        self.assertIn("回到上层", win.status.text(), "说清楚怎么回去")
        self.assertIn("subdir", win.path_label.text(), "位置栏要标出进到哪一层")

    def test_double_click_own_protocol_dir_asks_for_that_level(self) -> None:
        """本版通道双击目录 → 私有 ``0x7E`` 带路径（1.6.5 才有这条路）。

        以前那条"没有目录清单这条路"的说法已经作废 —— 现在根清单只有一条
        目录，不能进目录的话对方看到的就是个死条目。
        """
        win = self._window()
        self._feed(ALICE, [{"name": "subdir", "size": 0, "mtime": 0,
                            "dir": True, "source": "linx"}])
        win._on_double_click(win.table.item(self._row_of(win, "subdir"), 0))   # noqa: SLF001
        self.assertNotIn("linx-open", [item[0] for item in self.sent])
        self.assertIn(("ask-dir", ALICE, "subdir"), self.sent)
        self.assertEqual(self.engine.share_list_of(ALICE), [])

    def test_going_deeper_appends_to_the_path(self) -> None:
        """``soft`` 里再双击 ``sub`` → 路径是 ``soft\\sub``（不是又一个 ``sub``）。"""
        win = self._window()
        self._feed(ALICE, [{"name": "soft", "size": 0, "mtime": 0,
                            "dir": True, "source": "linx"}])
        win._on_double_click(win.table.item(self._row_of(win, "soft"), 0))   # noqa: SLF001
        self._feed(ALICE, [{"name": "sub", "size": 0, "mtime": 0,
                            "dir": True, "source": "linx"}])
        win._on_double_click(win.table.item(self._row_of(win, "sub"), 0))    # noqa: SLF001
        self.assertIn(("ask-dir", ALICE, "soft\\sub"), self.sent)

    def test_go_up_asks_for_the_parent_level(self) -> None:
        """退一层 = 按**父目录**那份清单再问一次（带路径），不是清空。"""
        win = self._window()
        self._feed(ALICE, [{"name": "soft", "size": 0, "mtime": 0,
                            "dir": True, "source": "linx"}])
        win._on_double_click(win.table.item(self._row_of(win, "soft"), 0))   # noqa: SLF001
        self._feed(ALICE, [{"name": "sub", "size": 0, "mtime": 0,
                            "dir": True, "source": "linx"}])
        win._on_double_click(win.table.item(self._row_of(win, "sub"), 0))    # noqa: SLF001
        self.sent.clear()
        win.go_up()
        self.assertIn(("ask-dir", ALICE, "soft"), self.sent, "退一层就再问 soft")
        win.go_up()
        self.assertIn(("ask", ALICE), self.sent, "退到根就重新要根清单")

    def test_dotdot_row_is_the_first_row_and_goes_up(self) -> None:
        """★ 进目录后**第一行是 ``..`` 文件夹**，双击它退回上层（1.6.6）。

        用户原话："不要上一层按钮，应在双击文件夹进去后第一行显示 ``..``
        文件夹，双击后回到上层。"
        """
        from linx.ui.share_window import UP_NAME

        mine = self._make_my_share()
        base = os.path.basename(mine)
        win = self._window()
        self.assertNotIn(
            UP_NAME, [win.table.item(r, 0).text() for r in range(win.table.rowCount())],
            "停在根上不该有 ..",
        )
        win._on_double_click(win.table.item(self._row_of(win, base), 0))   # noqa: SLF001
        self.assertEqual(win.table.item(0, 0).text(), "..", ".. 必须在第一行")
        self.assertEqual(win.table.item(0, 1).text(), "目录", ".. 是目录")
        self.assertEqual(win.table.item(0, 2).text(), "", ".. 没有大小")
        self.assertEqual(win.table.item(0, 5).text(), "", ".. 不属于任何人")
        win._on_double_click(win.table.item(0, 0))                         # noqa: SLF001
        names = [win.table.item(r, 0).text() for r in range(win.table.rowCount())]
        self.assertEqual(names, [base], "双击 .. 回到根清单")

    # ---- 1.8.42：进目录要"清屏"，只显示当前那一家的这一层（§2.131）----

    def test_entering_my_dir_hides_other_peers_root_rows(self) -> None:
        """★ 用户 2026-11-16 报障："进入子目录后还会显示进入前的其他文件或目录"。

        根因**不是** Qt 忘了 ``setRowCount(0)``（``_recompute()`` 一直有清），
        而是 ``_rows()`` 无条件把本机 + 每个对端摊成一张聚合表：双击目录只
        换了当前那一家的层，别人的根条目还赖在下面，看起来像"没清屏"。
        原版是整张表换成那一层；退回根层才恢复合集。
        """
        mine = self._make_my_share()
        base = os.path.basename(mine)
        win = self._window()
        self._feed(ALICE, [{"name": "a.pdf", "size": 1, "mtime": 0, "dir": False}])
        self._feed(BOB, [{"name": "bobdir", "size": 1, "mtime": 0, "dir": True}])
        root = [win.table.item(r, 0).text() for r in range(win.table.rowCount())]
        self.assertEqual(root, [base, "a.pdf", "bobdir"], "根层是聚合表")

        win._on_double_click(win.table.item(self._row_of(win, base), 0))
        names = [win.table.item(r, 0).text() for r in range(win.table.rowCount())]
        self.assertEqual(names, ["..", "mine.txt", "soft_sub"],
                         "进目录后只该剩 .. 和这一家的这一层")
        self.assertNotIn("a.pdf", names)
        self.assertNotIn("bobdir/", names)

        win.go_up()
        names = [win.table.item(r, 0).text() for r in range(win.table.rowCount())]
        self.assertEqual(names, root, "退回根层要恢复所有人的合集")

    def test_entering_remote_dir_shows_only_that_peer_level(self) -> None:
        """远端目录：等回包期间、回包到达后都不许混进别人的根条目。"""
        win = self._window()
        self._feed(
            ALICE,
            [{"name": "soft", "size": 1, "mtime": 0, "dir": True, "index": 4}],
        )
        self._feed(BOB, [{"name": "bobdir", "size": 1, "mtime": 0, "dir": True}])
        win._on_double_click(win.table.item(self._row_of(win, "soft"), 0))
        self.assertEqual(
            [win.table.item(r, 0).text() for r in range(win.table.rowCount())],
            [".."], "等 0x95 的期间不该还挂着 BOB 的根条目",
        )
        self._feed(
            ALICE,
            [{"name": "inner.txt", "size": 1, "mtime": 0,
              "dir": False, "index": 7}],
        )
        names = [win.table.item(r, 0).text() for r in range(win.table.rowCount())]
        self.assertEqual(names, ["..", "inner.txt"])
        self.assertNotIn("bobdir/", names)
        self.assertNotIn("soft/", names, "父目录那一条也不属于这一层")

    def test_refresh_returns_to_the_aggregated_root(self) -> None:
        """点「刷新」= 从头再来一遍，必须退出目录层、恢复聚合表。"""
        mine = self._make_my_share()
        base = os.path.basename(mine)
        win = self._window()
        self._feed(BOB, [{"name": "bobdir", "size": 1, "mtime": 0, "dir": True}])
        win._on_double_click(win.table.item(self._row_of(win, base), 0))
        self.assertEqual(win._focus, "", "进的是本机目录")   # noqa: SLF001
        win.refresh()
        self.assertIsNone(win._focus)                       # noqa: SLF001
        names = [win.table.item(r, 0).text() for r in range(win.table.rowCount())]
        self.assertIn(base, names, "本机回到共享目录本身那一条")
        self.assertNotIn("..", names, "退回根层不该还有 ..")

    # ---- 1.8.43：对端回报的 . / .. 一律不上表（§2.131）------------------

    def test_peer_dotdot_entry_is_dropped_not_drawn_twice(self) -> None:
        """★ 用户 2026-11-16 截图圈着"两个点"：进 PerfLogs 后表里出现两行 ``..``。

        第 1 行是界面自己画的导航行，第 2 行是**原版 ``0x95`` 把 ``..`` 当普通
        目录条目回了一条**（文件夹 / 该目录自己的修改时间 / 来自于 都有值）。
        导航行只能有一行，而且必须是界面画的那行（对端那条没有 ``UP_SOURCE``）。
        """
        win = self._window()
        self._feed(
            ALICE,
            [{"name": "PerfLogs", "size": 0, "mtime": 0, "dir": True, "index": 3}],
        )
        win._on_double_click(win.table.item(self._row_of(win, "PerfLogs"), 0))
        self._feed(ALICE, [
            {"name": "..", "size": 0, "mtime": 1761243676, "dir": True, "index": 3},
            {"name": "inner.txt", "size": 1, "mtime": 0, "dir": False, "index": 7},
        ])
        names = [win.table.item(r, 0).text() for r in range(win.table.rowCount())]
        self.assertEqual(names, ["..", "inner.txt"], "只留一行 ..，且不带斜杠")
        self.assertEqual(win.table.rowCount(), 2, "整个表就两行，不许出现第二行两个点")
        self.assertEqual(win.table.item(0, 5).text(), "", "导航行不属于任何人")
        self.assertEqual(win.table.item(0, 1).text(), "目录", "导航行类型是目录")

        win._on_double_click(win.table.item(0, 0))       # noqa: SLF001
        self.assertIsNone(win._focus)                    # noqa: SLF001
        self.assertEqual(win.table.rowCount(), 0, "回根时旧清单被清掉、对端重发前是空的")
        self._feed(
            ALICE,
            [{"name": "PerfLogs", "size": 0, "mtime": 0, "dir": True, "index": 3}],
        )
        self.assertEqual(
            [win.table.item(r, 0).text() for r in range(win.table.rowCount())],
            ["PerfLogs"], "根层恢复聚合表（目录名不带斜杠，§2.133）",
        )

    def test_engine_drops_nav_rows_and_purges_cached_ones(self) -> None:
        """引擎层也挡住，并顺手清掉 v143 已经缓存进内存的那一条。"""
        self.engine._merge_share_entries(              # noqa: SLF001
            ALICE,
            [{"name": "..", "dir": True}, {"name": "a.txt", "dir": False}],
        )
        self.assertEqual(
            [e["name"] for e in self.engine.share_list_of(ALICE)], ["a.txt"]
        )
        # 程序是先跑起来、后修的 ⇒ 内存 bucket 里可能已经躺着一条 ..
        self.engine._share_lists[ALICE] = [{"name": "..", "dir": True}]  # noqa: SLF001
        self.engine._merge_share_entries(              # noqa: SLF001
            ALICE, [{"name": "b.txt", "dir": False}]
        )
        self.assertEqual(
            [e["name"] for e in self.engine.share_list_of(ALICE)], ["b.txt"]
        )

    def test_dotdot_row_cannot_be_downloaded(self) -> None:
        """``..`` 只是导航，不许被当成可下载的条目。"""
        from linx.ui.share_window import UP_NAME

        mine = self._make_my_share()
        base = os.path.basename(mine)
        win = self._window()
        win._on_double_click(win.table.item(self._row_of(win, base), 0))   # noqa: SLF001
        win.select_none()
        win.table.selectRow(0)              # 只选 ..
        self.assertFalse(win.get_btn.isEnabled(), "只选 .. 时「下载」要灰掉")
        self.assertEqual(win._selected_keys(), set())                      # noqa: SLF001
        self.assertNotIn(UP_NAME, [k[1] for k in win._selected_keys()])    # noqa: SLF001

    # ---- 取消共享（用户 2026-10-27："突然发现没有取消共享的地方"）----

    def test_right_click_my_item_offers_cancel(self) -> None:
        mine = self._make_my_share()
        base = os.path.basename(mine)
        win = self._window()
        row = self._row_of(win, base)
        texts = [a.text() for a in win._menu_for_row(row).actions() if a.text()]   # noqa: SLF001
        self.assertIn(f"取消共享「{base}」", texts)
        self.assertIn("取消全部共享", texts)
        self.assertIn("设置我的共享文件…", texts)

    def test_right_click_someone_elses_item_has_no_cancel(self) -> None:
        """别人的条目上不该出现"取消共享" —— 取消了也管不着。"""
        win = self._window()
        self._feed(ALICE, [{"name": "a.txt", "size": 1, "mtime": 0,
                            "dir": False, "source": "linx"}])
        texts = [a.text() for a in win._menu_for_row(self._row_of(win, "a.txt")).actions()  # noqa: SLF001
                 if a.text()]
        self.assertFalse([t for t in texts if t.startswith("取消共享")])
        self.assertIn("设置我的共享文件…", texts)

    def test_cancel_share_removes_only_that_item(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            os.makedirs(os.path.join(folder, "soft"))
            solo = os.path.join(folder, "solo.txt")
            with open(solo, "w", encoding="utf-8") as fp:
                fp.write("x")
            self.settings.share_items = [os.path.join(folder, "soft"), solo]
            self.settings.share_enabled = True
            win = self._window()
            self.assertEqual(
                [e["name"] for e in self.engine.share_entries()], ["soft", "solo.txt"]
            )
            self.assertTrue(win.cancel_share("soft"))
            self.assertEqual(self.settings.share_items, [solo])
            self.assertEqual(self.settings.share_dir, "")
            self.assertEqual([e["name"] for e in self.engine.share_entries()],
                             ["solo.txt"])
            # 表里那条也没了
            names = [win.table.item(r, 0).text() for r in range(win.table.rowCount())]
            self.assertEqual(names, ["solo.txt"])

    def test_cancel_all_share_turns_sharing_off(self) -> None:
        self._make_my_share()
        win = self._window()
        self.assertTrue(win.table.rowCount())
        win.cancel_all_share()
        self.assertEqual(self.settings.share_items, [])
        self.assertFalse(self.settings.share_enabled, "全取消了就该把开关也关掉")
        self.assertEqual(win.table.rowCount(), 0)
        self.assertIn("已取消全部共享", win.status.text())

    def test_refresh_returns_everyone_to_the_root(self) -> None:
        """「刷新」是从头再来：所有人（含本机）都退回根清单。"""
        mine = self._make_my_share()
        base = os.path.basename(mine)
        win = self._window()
        win._on_double_click(win.table.item(self._row_of(win, base), 0))   # noqa: SLF001
        self.assertEqual(win.table.item(0, 0).text(), "..")
        win.refresh()
        names = [win.table.item(r, 0).text() for r in range(win.table.rowCount())]
        self.assertEqual(names, [base], "本机回到根清单那一条")
        self.assertNotIn("..", names, "回到根就没有 .. 了")

    def test_signals_after_window_closed_do_not_touch_dead_widgets(self) -> None:
        """窗口关掉（C++ 对象已删）之后再来信号，**不许抛异常**。

        1.6.2 的 bug：`peersChanged` 接的是个 lambda，没有接收者对象可依附，
        PySide 不会自动断开；关窗后再来一次在线状态扫描就报一片
        ``Internal C++ object already deleted``，日志每分钟刷一屏。
        """
        from linx.ui.share_window import ShareWindow
        from shiboken6 import delete as _cpp_delete

        # 不用 _window()：它会注册 deleteLater 清理，而这里要先把 C++ 删掉，
        # 之后再 deleteLater 反而会抛「already deleted」
        win = ShareWindow(self.app)
        # 直接销毁 C++ 对象 == 主窗口关窗时 `_on_share_window_closed` 做的
        # `deleteLater()` 真正生效之后的那个状态（测试里没有事件循环去等它）
        _cpp_delete(win)
        # 走到这里不抛异常就算过；`_alive()` 此时应为 False
        self.assertFalse(win._alive())   # noqa: SLF001
        win._recompute()                 # noqa: SLF001
        win._on_peers_changed()          # noqa: SLF001
        win._on_share_list(ALICE, [])    # noqa: SLF001
        win._on_share_error(ALICE, "Input Password")   # noqa: SLF001

    def test_password_request_prompts_and_submits(self) -> None:
        from unittest.mock import patch

        win = self._window()
        with patch.object(
            win,
            "ask_password_text",
            return_value=("123456", True),
        ):
            self.app.shareError.emit(ALICE, "Input Password")
        self.assertIn(("linx-pwd", ALICE, "123456"), self.sent)
        # ★ 1.7.1：交完密码只发 0x92。以前这里还会发一条 0x90（附加段空/带密码），
        #   在原版眼里等于"又交了一次空密码" ⇒ 回 `Password not correct` ⇒
        #   用户输对了却看到"共享密码不正确"（§2.84 ⑭ 的报障）。
        self.assertNotIn(("linx-ask", ALICE, "pwd"), self.sent)

    def test_two_channels_asking_for_password_prompt_only_once(self) -> None:
        """★ 两条通道都说"要密码"时只弹**一个**密码框（1.6.7）。

        一次「要清单」同时发本版 ``0x7E`` 和原版 ``0x94``，对方设了密码就
        两条都回错误 —— 不拦一下用户会被连弹两个一模一样的框。
        """
        from unittest.mock import patch

        win = self._window()
        with patch.object(
            win,
            "ask_password_text",
            return_value=("123456", True),
        ) as ask:
            self.app.shareError.emit(ALICE, "Input Password")   # 例如 0x7E
            self.app.shareError.emit(ALICE, "Input Password")   # 例如 0x91
        self.assertEqual(ask.call_count, 1, "同一个人这一轮只问一次")
        self.assertIn(("linx-pwd", ALICE, "123456"), self.sent)

    def test_refresh_lets_the_password_dialog_come_back(self) -> None:
        """点了「取消」之后，用户再点「刷新」应该还能重新输。"""
        from unittest.mock import patch

        win = self._window()
        with patch.object(win, "ask_password_text", return_value=("", False)):
            self.app.shareError.emit(ALICE, "Input Password")
        win._pwd_prompted.add(ALICE)          # noqa: SLF001
        win.refresh()                          # noqa: SLF001
        self.assertEqual(win._pwd_prompted, set())   # noqa: SLF001

    def test_wrong_password_just_reports(self) -> None:
        win = self._window()
        self.app.shareError.emit(ALICE, "Password not correct")
        self.assertIn("密码不正确", win.status.text())
        self.assertNotIn("linx-pwd", [item[0] for item in self.sent])

    # ---- 「输入密码…」按钮（§2.85 ⑫）----

    def test_there_is_an_input_password_button(self) -> None:
        """★ 用户原话：「没有地方让我输入密码」。

        对方**同时**有要密码和不要密码的共享时，表里已经有内容了，看起来
        "已经列全了"，可要密码那部分一直不出现；自动弹的框一旦被取消，
        就再也没有入口。所以按钮必须**总在**。
        """
        win = self._window()
        self.assertTrue(hasattr(win, "pwd_btn"))
        self.assertIn("输入密码", win.pwd_btn.text())
        self.assertTrue(win.pwd_btn.isEnabled())

    def test_input_password_button_submits_for_the_selected_peer(self) -> None:
        from unittest.mock import patch

        win = self._window()
        self._feed(ALICE, [{"name": "a.txt", "size": 1, "mtime": 0, "dir": False}])
        self._feed(BOB, [{"name": "b.txt", "size": 1, "mtime": 0, "dir": False}])
        self.sent.clear()
        self._click_row(win, BOB, "b.txt")
        with patch.object(
            win,
            "ask_password_text",
            return_value=("s3cret", True),
        ):
            self.assertTrue(win.ask_password())
        self.assertIn(("linx-pwd", BOB, "s3cret"), self.sent)
        self.assertNotIn(("linx-pwd", ALICE, "s3cret"), self.sent, "只交给选中的那个")

    def test_input_password_falls_back_to_the_peer_we_came_from(self) -> None:
        from unittest.mock import patch

        win = self._window()
        self.sent.clear()
        win.select_peer(ALICE)               # 等价于从聊天窗那颗按钮进来
        with patch.object(
            win,
            "ask_password_text",
            return_value=("123456", True),
        ):
            self.assertTrue(win.ask_password())
        self.assertIn(("linx-pwd", ALICE, "123456"), self.sent)

    def test_input_password_without_a_peer_explains_instead_of_crashing(self) -> None:
        win = self._window()
        for ip in (ALICE, BOB):
            self.engine.service.peers.pop(ip, None)
        self.assertFalse(win.ask_password())
        self.assertIn("选中", win.status.text())

    def test_cancelling_the_password_box_is_not_fatal(self) -> None:
        from unittest.mock import patch

        win = self._window()
        self._feed(ALICE, [{"name": "a.txt", "size": 1, "mtime": 0, "dir": False}])
        self.sent.clear()
        self._click_row(win, ALICE, "a.txt")
        with patch.object(win, "ask_password_text", return_value=("", False)):
            self.assertFalse(win.ask_password())
        self.assertEqual(self.sent, [], "取消了就什么都别发")
        self.assertIn("取消", win.status.text())

    def test_whitespace_only_password_is_sent_as_is(self) -> None:
        """★ 1.7.3：**用户输什么就发什么**，不许替他把空白"判废"。

        用户原话（2026-10-30）：「密码就是两个空格，你不能纯空白一律不发」。
        1.7.2 曾在这里 `if not password.strip(): return False`，等于把用户
        **唯一正确的密码**拦死在本地 —— 对端是逐字节比密码的（§2.84 ⑭），
        "看起来是空白"不等于"不是密码"。
        """
        from unittest.mock import patch

        win = self._window()
        self._feed(ALICE, [{"name": "a.txt", "size": 1, "mtime": 0, "dir": False}])
        self.sent.clear()
        self._click_row(win, ALICE, "a.txt")
        for raw in ("  ", " ", ""):
            self.sent.clear()
            with patch.object(win, "ask_password_text", return_value=(raw, True)):
                self.assertTrue(win.ask_password(), f"{raw!r} 应该照原样发出去")
            self.assertIn(("linx-pwd", ALICE, raw), self.sent)
            self.assertIn("已提交密码", win.status.text())

    def test_password_box_has_no_always_on_diagnostics(self) -> None:
        """★ 1.7.7：框下面**不许**常驻"已输入 N 个字符"这类诊断信息。

        1.7.2 为了自证"字到底进没进框"，在密码框下面实时打字符数 / "还没输入
        任何字符…"。用户看到的第一反应是「这里的诊断信息去掉」—— 他说得对：
        那是给开发者看的，不是给用户看的。同一个目的现在由「显示密码」勾选框
        完成：自己看一眼比数圆点强。

        保留的只有**到上限**那一句（静默截断必须说一声），见
        :meth:`test_password_box_has_a_length_limit`。
        """
        from linx.ui.share_window import PasswordDialog

        dlg = PasswordDialog(None, "alice")
        try:
            self.assertTrue(dlg.hint.isHidden(), "空着的时候不许占位")
            self.assertEqual(dlg.hint.text(), "")
            dlg.edit.setText("123456")
            self.assertTrue(dlg.hint.isHidden(), "输了字也不许冒出来")
            self.assertEqual(dlg.hint.text(), "")
            dlg.edit.setText("  ")
            self.assertTrue(dlg.hint.isHidden(), "全是空格也不许冒出来")
            self.assertEqual(dlg.text(), "  ", "不许替用户 strip")
        finally:
            dlg.deleteLater()

    def test_password_box_can_show_the_plain_text(self) -> None:
        """★ 1.7.4：「显示密码」勾选框 —— 治的是这次事故的真正病根。

        密码框按惯例不回显，用户看到的"两个空格"其实是两个**下划线**
        （抓包定案：原版自己发的是 `5F 5F 00`，§2.84 ⑱）。串圆点里
        `__` 和 `  ` 长得一模一样，不勾明文就完全无从自纠。
        """
        from PySide6.QtWidgets import QLineEdit

        from linx.ui.share_window import PasswordDialog

        dlg = PasswordDialog(None, "alice")
        try:
            self.assertEqual(dlg.edit.echoMode(), QLineEdit.Password, "默认必须遮住")
            dlg.edit.setText("__")
            dlg.show_pwd.setChecked(True)
            self.assertEqual(dlg.edit.echoMode(), QLineEdit.Normal, "勾上要看得见")
            self.assertEqual(dlg.text(), "__", "看清楚后原文还是那两个下划线")
            dlg.show_pwd.setChecked(False)
            self.assertEqual(dlg.edit.echoMode(), QLineEdit.Password, "取消勾选要遮回去")
        finally:
            dlg.deleteLater()

    def test_password_box_has_a_length_limit(self) -> None:
        """★ 1.7.6：密码框要有**明确上限**，而且到顶时得说出来。

        原版**没有**上限（举证见 `share_proto.PWD_MAX_CHARS`：138 个对话框里四个
        密码框都是标准 Edit，但全程序 ``EM_SETLIMITTEXT`` 只有两个死封装、
        从未被调用 ⇒ 走系统默认 ``0x7FFFFFFE``）。所以 256 是我们按
        "报文体积 + 真实口令长度"定的工程值。这里盯两条：

          ① 框真的带 ``maxLength`` —— 否则把一整段文字粘进密码框，它会原样
             进报文（256 字 GBK = 512 字节 + 加扰，虽然不炸，但毫无意义）；
          ② 到顶时 hint 必须**说出来** —— ``QLineEdit`` 超上限是**静默截断**，
             不说的话用户会以为整段都输进去了，报障时又是一笔糊涂账。
        """
        from linx.model import share_proto
        from linx.ui.share_window import PasswordDialog

        dlg = PasswordDialog(None, "alice")
        try:
            self.assertEqual(share_proto.PWD_MAX_CHARS, 256)
            self.assertEqual(dlg.edit.maxLength(), share_proto.PWD_MAX_CHARS)
            dlg.edit.setText("x" * 300)
            self.assertEqual(len(dlg.text()), share_proto.PWD_MAX_CHARS, "超上限只能进 256 个")
            self.assertIn("已达上限", dlg.hint.text())
        finally:
            dlg.deleteLater()

    def test_share_settings_password_box_uses_the_same_limit(self) -> None:
        """自己设的共享密码与"输别人密码"**必须同一个上限**。

        否则能设 300 字、别人那边只进得去 256 字 —— 一个永远进不去的共享。
        """
        from linx.model import share_proto
        from linx.ui.share_window import ShareSettingsDialog

        dialog = ShareSettingsDialog(self.app)
        try:
            self.assertEqual(dialog.pwd_edit.maxLength(), share_proto.PWD_MAX_CHARS)
        finally:
            dialog.deleteLater()

    def test_stale_error_after_submitting_does_not_overwrite_the_status(self) -> None:
        """★ 1.6.9：输完密码后，**上一批**里还在路上的"要密码"不许再改状态栏。

        回归用户原话：「我输入了正确的密码还报密码不对」—— 一次要清单会发三条
        通道，对方三条应答几乎同时到；用户输密码时，剩下两条往往还在路上。
        """
        from unittest.mock import patch

        win = self._window()
        self._feed(ALICE, [{"name": "a.txt", "size": 1, "mtime": 0, "dir": False}])
        self._click_row(win, ALICE, "a.txt")
        with patch.object(win, "ask_password_text", return_value=("123456", True)):
            self.assertTrue(win.ask_password())
        self.assertIn("已提交密码", win.status.text())
        # 这两条是上一批请求的尾巴
        self.app.shareError.emit(ALICE, "Input Password")
        self.app.shareError.emit(ALICE, "Input Password")
        self.assertIn("已提交密码", win.status.text(), "尾巴不许盖掉状态")

    def test_wrong_password_message_survives_the_stale_burst(self) -> None:
        """「密码不正确」之后紧跟着的"要密码"是尾巴，不能把它盖成"需要密码"。"""
        win = self._window()
        self.app.shareError.emit(ALICE, "Password not correct")
        self.assertIn("密码不正确", win.status.text())
        self.app.shareError.emit(ALICE, "Input Password")
        self.assertIn("密码不正确", win.status.text())

    def test_prompt_is_marked_before_the_modal_box_opens(self) -> None:
        """弹框期间（模态嵌套事件循环）到达的"要密码"不能再弹第二个框。

        1.6.8 的 ``ask_password`` 先 ``discard`` 再弹，于是框还开着就又被弹一个
        —— 用户看到的是"输一次弹两次"。
        """
        from unittest.mock import patch

        win = self._window()
        self._feed(ALICE, [{"name": "a.txt", "size": 1, "mtime": 0, "dir": False}])
        self._click_row(win, ALICE, "a.txt")
        seen: list[bool] = []

        def fake_get_text(*_a, **_k):
            # 模拟"框还开着的时候来了一条错误"
            seen.append(ALICE in win._pwd_prompted)   # noqa: SLF001
            self.app.shareError.emit(ALICE, "Input Password")
            return "123456", True

        with patch.object(win, "ask_password_text", side_effect=fake_get_text) as ask:
            win.ask_password()
        self.assertEqual(seen, [True], "弹框前必须先记上，否则会连环弹")
        self.assertEqual(ask.call_count, 1, "只许弹一次")

    def test_right_click_someone_elses_row_offers_the_password(self) -> None:
        """别人那一行右键 → 「输入 xx 的共享密码…」，省得先想"该找谁"。"""
        win = self._window()
        self._feed(ALICE, [{"name": "a.txt", "size": 1, "mtime": 0, "dir": False}])
        menu = win._menu_for_row(self._row_of(win, "a.txt"))   # noqa: SLF001
        labels = [action.text() for action in menu.actions()]
        self.assertTrue(
            any("共享密码" in text for text in labels), f"菜单里没有输密码：{labels}"
        )
        self.assertFalse(any("取消共享" in text for text in labels), "别人的条目不能取消")

    def test_right_click_my_own_row_has_no_password_entry(self) -> None:
        win = self._window()
        with tempfile.TemporaryDirectory() as folder:
            os.makedirs(os.path.join(folder, "soft"))
            self.app.settings.share_items = [os.path.join(folder, "soft")]
            self.app.settings.share_enabled = True
            win.refresh_local()
            win._recompute()                       # noqa: SLF001
            rows = [
                row for row in range(win.table.rowCount())
                if str(win.table.item(row, 0).data(Qt.UserRole + 1)) == ""
            ]
            self.assertTrue(rows, "本机共享没列出来")
            menu = win._menu_for_row(rows[0])      # noqa: SLF001
            labels = [action.text() for action in menu.actions()]
        self.assertFalse(any("共享密码" in text for text in labels), labels)

    def test_select_peer_selects_his_rows(self) -> None:
        win = self._window()
        self._feed(ALICE, [{"name": "a.txt", "size": 1, "mtime": 0, "dir": False}])
        self._feed(BOB, [{"name": "b.txt", "size": 1, "mtime": 0, "dir": False}])
        win.select_peer(BOB)
        picked = win._selected_keys()   # noqa: SLF001
        self.assertEqual(picked, {(BOB, "b.txt")})

    # ---- 「设置我的共享文件」 ----

    def test_settings_dialog_takes_files_and_folders(self) -> None:
        """★ 共享列表里**文件和文件夹都能加、可以多个**（1.6.6）。

        用户原话："现在只能共享文件夹，无法共享单个文件，并且也无法共享
        多个文件夹和文件。"
        """
        from linx.ui.share_window import ShareSettingsDialog

        with tempfile.TemporaryDirectory() as folder:
            os.makedirs(os.path.join(folder, "sub"))
            solo = os.path.join(folder, "solo.txt")
            with open(solo, "w", encoding="utf-8") as fp:
                fp.write("x")
            dialog = ShareSettingsDialog(self.app)
            self.addCleanup(dialog.deleteLater)
            dialog._add_item(folder)      # noqa: SLF001
            dialog._add_item(solo)        # noqa: SLF001
            dialog._add_item(solo)        # 同一个不许加两遍
            dialog.enable_check.setChecked(True)
            dialog.pwd_edit.setText("s3cret")
            dialog.tip_edit.setText("老地方")
            values = dialog.values()
            self.assertEqual(dialog.list.count(), 2)
        self.assertEqual(values["share_items"], [folder, solo])
        self.assertEqual(values["share_dir"], "", "老字段要清空，别两处都存")
        self.assertTrue(values["share_enabled"])
        self.assertEqual(values["share_password"], "s3cret")
        self.assertEqual(values["share_password_tip"], "老地方")

    def test_settings_dialog_removes_items(self) -> None:
        from linx.ui.share_window import ShareSettingsDialog

        with tempfile.TemporaryDirectory() as folder:
            solo = os.path.join(folder, "solo.txt")
            with open(solo, "w", encoding="utf-8") as fp:
                fp.write("x")
            dialog = ShareSettingsDialog(self.app)
            self.addCleanup(dialog.deleteLater)
            dialog._add_item(folder)      # noqa: SLF001
            dialog._add_item(solo)        # noqa: SLF001
            dialog.list.selectAll()
            dialog._remove_selected()     # noqa: SLF001
            self.assertEqual(dialog.items(), [])
            self.assertFalse(dialog.values()["share_enabled"], "空清单不许算开共享")

    def test_settings_dialog_prefills_legacy_share_dir(self) -> None:
        """老配置只有 `share_dir` —— 打开对话框要把它显示出来，别让用户重设。"""
        from linx.ui.share_window import ShareSettingsDialog

        with tempfile.TemporaryDirectory() as folder:
            self.settings.share_dir = folder
            self.settings.share_items = []
            dialog = ShareSettingsDialog(self.app)
            self.addCleanup(dialog.deleteLater)
            self.assertEqual(dialog.items(), [folder])

    def test_open_my_settings_writes_through_app(self) -> None:
        from unittest.mock import patch

        win = self._window()
        with tempfile.TemporaryDirectory() as folder:
            with patch(
                "linx.ui.share_window.ShareSettingsDialog.exec",
                return_value=1,
            ), patch(
                "linx.ui.share_window.ShareSettingsDialog.values",
                return_value={
                    "share_items": [folder],
                    "share_dir": "",
                    "share_enabled": True,
                    "share_password": "",
                    "share_password_tip": "",
                },
            ):
                win.open_my_settings()
            # 目录还在的时候才查得了 engine（它会过滤不存在的路径）
            self.assertEqual(self.settings.share_items, [folder])
            self.assertEqual(self.engine.share_items(), [folder])
        self.assertTrue(self.app.updated)


# --------------------------------------------------------------------------
# 1.8.5：用户逐张截图对标的界面改造（群视图 / 群聊窗 / 群共享 / 设置页）
# --------------------------------------------------------------------------

class TestGroupUI185(_EngineCase):
    """每条反馈都要有**机器可验**的判据，不能只靠肉眼看截图。"""

    def setUp(self) -> None:
        super().setUp()
        _qapp()
        self.app = _FakeApp(self.engine, self.settings)
        self.online(ALICE, BOB)

    def _group(self) -> dict:
        group = self.make_group(members=(ALICE, BOB))
        self.settings.chat_groups = [group]
        return group

    # ---- 成员行：IP 在行尾、行宽按字宽钉住、能横向拖（用户两次指出）----

    def test_member_entries_put_ip_last_and_self_has_no_ip(self) -> None:
        from linx.ui.group_panels import group_member_entries

        entries = group_member_entries(self.app, self._group())
        self.assertEqual(len(entries), 3, "原版成员数含自己：2/2 是自己 + 对方")
        self.assertEqual(entries[0]["ip"], "", "双击自己不能开单聊窗")
        for entry, ip in zip(entries[1:], (ALICE, BOB)):
            self.assertEqual(entry["ip"], ip)
            self.assertTrue(entry["text"].endswith(ip), "IP 必须在最后")

    def test_member_row_width_keeps_ip_reachable(self) -> None:
        """行尾 IP 要能靠底部横向滚动条拖到 —— 断言滚动条真的存在。"""
        from PySide6.QtGui import QFontMetrics
        from PySide6.QtWidgets import QListWidget
        from linx.ui.group_panels import add_member_row

        lst = QListWidget()
        lst.resize(120, 90)
        lst.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        lst.setTextElideMode(Qt.ElideNone)
        text = "PC(7070FC074F17) (DESKTOP-CJHATP8) 192.168.134.1"
        item = add_member_row(lst, text, "192.168.134.1")
        self.assertGreaterEqual(
            item.sizeHint().width(),
            QFontMetrics(lst.font()).horizontalAdvance(text),
            "行宽按字宽给，QListWidget 才撑得出横向滚动条",
        )
        self.assertEqual(item.data(Qt.UserRole + 1), "192.168.134.1")
        lst.show()
        QApplication.processEvents()
        self.assertGreater(lst.horizontalScrollBar().maximum(), 0)
        lst.close()

    # ---- 群聊窗右栏「成员列表(n/n)」 ----

    def test_group_chat_member_panel_shows_count_and_ips(self) -> None:
        from linx.ui.group_chat import GroupChatWindow

        win = GroupChatWindow(self.app, self._group()["id"])
        self.addCleanup(win.deleteLater)
        self.assertEqual(win.member_list.count(), 3)
        self.assertEqual(win.member_count_label.text(), "成员列表(3/3)")
        self.assertTrue(win.member_list.item(1).text().endswith(ALICE))
        self.assertTrue(win.member_list.item(2).text().endswith(BOB))

    def test_double_click_member_emits_chat_request(self) -> None:
        """双击成员 = 单聊；双击自己不动作（原版行为）。"""
        from linx.ui.group_chat import GroupChatWindow

        win = GroupChatWindow(self.app, self._group()["id"])
        self.addCleanup(win.deleteLater)
        got: list[str] = []
        win.chatRequested.connect(got.append)
        win.member_list.itemDoubleClicked.emit(win.member_list.item(1))
        win.member_list.itemDoubleClicked.emit(win.member_list.item(0))
        self.assertEqual(got, [ALICE])

    # ---- 主窗「群」视图：双击成员行单聊 / 群行群聊 / 首行菜单 ----

    def test_group_view_double_click_dispatches_by_row_kind(self) -> None:
        from types import SimpleNamespace

        from PySide6.QtWidgets import QListWidget, QListWidgetItem
        from linx.ui.group_panels import add_member_row
        from linx.ui.main_window import MainWindow

        lst = QListWidget()
        calls: list[tuple] = []
        fake = SimpleNamespace(
            open_chat=lambda ip: calls.append(("chat", ip)),
            open_group_chat=lambda gid: calls.append(("group", gid)),
            _show_group_view_menu=lambda *_: calls.append(("menu",)),
            group_list=lst,
        )
        member = add_member_row(lst, "    │   └─ 用户11 (PC) 192.168.1.11", ALICE)
        member.setData(Qt.UserRole, "gid1")
        MainWindow._group_item_activated(fake, member)
        self.assertEqual(calls, [("chat", ALICE)])

        calls.clear()
        group_item = QListWidgetItem("研发组")
        group_item.setData(Qt.UserRole, "gid1")
        lst.addItem(group_item)
        MainWindow._group_item_activated(fake, group_item)
        self.assertEqual(calls, [("group", "gid1")])

        calls.clear()
        head = QListWidgetItem("创建或搜索群(双击)")
        head.setData(Qt.UserRole, "")
        lst.addItem(head)
        MainWindow._group_item_activated(fake, head)
        self.assertEqual(calls, [("menu",)])

    # ---- 群消息绝不弹单聊窗；普通消息仍照旧弹 ----

    def test_group_message_does_not_open_private_chat(self) -> None:
        from types import SimpleNamespace

        from linx.ui.main_window import MainWindow

        calls: list[tuple] = []
        fake = SimpleNamespace(
            app=SimpleNamespace(
                settings=SimpleNamespace(do_not_disturb=False,
                                         sound_enabled=False),
                peer=lambda ip: None,
            ),
            _toast=lambda *a, **kw: calls.append(("toast", a[0])),
            open_chat=lambda ip, **kw: calls.append(("chat", ip)),
            open_group_chat=lambda gid: calls.append(("group", gid)),
        )
        msg = SimpleNamespace(peer_ip="grp:8137e9f7", peer_name="研发组",
                              preview=lambda: "你好", direction=Direction.IN,
                              kind=None)
        MainWindow._on_message(fake, msg)
        self.assertEqual(calls, [("toast", "研发组")], "群消息绝不建单聊窗")

    def test_ordinary_message_still_opens_private_chat(self) -> None:
        from types import SimpleNamespace

        from linx.ui.main_window import MainWindow

        calls: list[tuple] = []
        win = SimpleNamespace(append_message=lambda m: None,
                              isActiveWindow=lambda: True)
        fake = SimpleNamespace(
            app=SimpleNamespace(
                settings=SimpleNamespace(do_not_disturb=False,
                                         sound_enabled=False),
                peer=lambda ip: None,
            ),
            _toast=lambda *a, **kw: None,
            _set_typing=lambda *a: None,
            _shake_chat_window=lambda *a: None,
            chat_windows={},
            _unread={},
            peer_tree=SimpleNamespace(set_unread=lambda *a: None),
            open_chat=lambda ip, **kw: (calls.append(("chat", ip)), win)[1],
        )
        msg = SimpleNamespace(peer_ip=ALICE, peer_name="用户11",
                              preview=lambda: "在吗", direction=Direction.IN,
                              kind=None)
        MainWindow._on_message(fake, msg)
        self.assertEqual(calls, [("chat", ALICE)])

    # ---- 「新建群」成员表：自己那行 ----

    def test_new_group_dialog_shows_self_but_does_not_save_it(self) -> None:
        from linx.ui.group_panels import NewGroupDialog

        dlg = NewGroupDialog(self.app)
        self.addCleanup(dlg.deleteLater)
        self.assertGreaterEqual(dlg.table.rowCount(), 2, "自己 + 在线好友")
        self.assertEqual(dlg.table.item(0, 5).text(), "自己")
        self.assertTrue(dlg._self_ips)
        self.assertIn(next(iter(dlg._self_ips)), dlg.table.checked_ips(),
                      "原版一进来就 ☑ 自己")
        self.assertFalse(set(dlg.values()["members"]) & dlg._self_ips,
                         "自己不能进成员表（否则给自己发邀请/C6、人数多算）")

    # ---- 群共享 ≠ 全局文件共享 ----

    def test_group_share_settings_is_per_group_not_global(self) -> None:
        from unittest.mock import patch

        from PySide6.QtWidgets import QDialog
        from linx.ui.group_panels import GroupShareDialog

        group = self._group()
        before = list(getattr(self.settings, "shared_paths", None) or [])
        dlg = GroupShareDialog(None, group, app=self.app)
        self.addCleanup(dlg.deleteLater)
        with tempfile.TemporaryDirectory() as folder:
            with patch(
                "linx.ui.group_panels.GroupShareSettingsDialog.exec",
                return_value=QDialog.Accepted,
            ), patch(
                "linx.ui.group_panels.GroupShareSettingsDialog.values",
                return_value=[folder],
            ):
                dlg._settings()
            self.assertEqual(group["share_paths"], [folder])
            self.assertTrue(group["share_entries"])
        self.assertEqual(list(getattr(self.settings, "shared_paths", None) or []),
                         before, "群共享绝不碰全局「文件共享」")

    def test_group_share_dialog_title_matches_original(self) -> None:
        from linx.ui.group_panels import GroupShareDialog

        dlg = GroupShareDialog(None, self._group(), app=self.app)
        self.addCleanup(dlg.deleteLater)
        self.assertIn("来自于群", dlg.windowTitle())
        self.assertNotIn("来源于群", dlg.windowTitle())


# --------------------------------------------------------------------------
# 1.8.21：用户实测「管理成员」前的密码框里**单选钮选不动**
# --------------------------------------------------------------------------
class TestIdentityRadioIsVisible1821(unittest.TestCase):
    """单选钮选中态必须**看得出来**。

    用户原话："点管理群成员按钮没法选择群主或者管理员"。实际状态是对的
    （``identity()`` 返回 owner），但全局 QSS 把 ``QRadioButton::indicator``
    画成了和复选框一样的方角白块，而且**只写了 ``QCheckBox::indicator:checked``**
    —— 三个身份单选钮看起来一模一样，点了毫无变化，自然被判成"选不动"。

    这条用**渲染前后的像素差**钉住，不靠"QSS 里有没有那行字符串"：样式表
    写错（比如 checked 规则被后面的规则盖掉）时字符串断言照样通过。
    """

    def setUp(self) -> None:
        self.app = _qapp()
        self._old = self.app.styleSheet()
        from linx.ui.theme import build_qss, get_palette

        self.app.setStyleSheet(build_qss(get_palette("linx")))

    def tearDown(self) -> None:
        self.app.setStyleSheet(self._old)

    def test_checked_radio_looks_different(self) -> None:
        from PySide6.QtWidgets import QRadioButton

        rb = QRadioButton("群主")
        self.addCleanup(rb.deleteLater)
        rb.resize(90, 22)
        rb.show()
        self.app.processEvents()
        off = rb.grab().toImage()
        rb.setChecked(True)
        self.app.processEvents()
        on = rb.grab().toImage()

        self.assertEqual(off.size(), on.size())
        diff = 0
        for y in range(on.height()):
            for x in range(24):          # 只看左侧指示器那一条，别把文字算进来
                if off.pixel(x, y) != on.pixel(x, y):
                    diff += 1
        self.assertGreater(
            diff, 20,
            "选中的单选钮和未选中的长得一样 —— 用户会以为点不动",
        )


class TestSettingsPickButtons(unittest.TestCase):
    def test_open_button_is_wide_enough_for_its_label(self) -> None:
        """全局 QSS 的 14px 左右 padding 让 44px 装不下「打开」。"""
        from PySide6.QtGui import QFontMetrics
        from PySide6.QtWidgets import QPushButton
        from linx.ui.settings_dialog import PATH_PICK_QSS
        from linx.ui.theme import build_qss, get_palette

        app = _qapp()
        old = app.styleSheet()
        try:
            app.setStyleSheet(build_qss(get_palette("steel")))
            plain = QPushButton("打开")
            self.assertGreater(plain.sizeHint().width(), 44,
                               "旧版写死 44px 必然裁掉「开」")
            fixed = QPushButton("打开")
            fixed.setStyleSheet(PATH_PICK_QSS)
            width = max(44, fixed.sizeHint().width())
            self.assertGreaterEqual(width, fixed.sizeHint().width())
            self.assertGreaterEqual(
                width,
                QFontMetrics(fixed.font()).horizontalAdvance("打开") + 12 + 2,
            )
        finally:
            app.setStyleSheet(old)


# --------------------------------------------------------------------------
# 1.8.6：用户实测「建群对方收不到邀请 / 群消息对方看不到」的三个真根因
# --------------------------------------------------------------------------

class TestGroupBugfix186(_EngineCase):
    """每一条都对应用户刚报的现象，判据全部机器可验。"""

    def setUp(self) -> None:
        super().setUp()
        _qapp()
        self.app = _FakeApp(self.engine, self.settings)
        self.online(ALICE, BOB)

    # ---- 根因 ①：群号码与 wire_gid 脱节 ---------------------------------

    def test_create_uses_the_dialog_group_no_for_wire_gid(self) -> None:
        no = "2451090932"
        group = groups_mod.create([], "66", [ALICE], no=no)
        self.assertEqual(group["no"], no)
        self.assertEqual(group["wire_gid"], format(int(no), "08x"),
                         "原版按群号的十六进制认群，两者必须出自同一个数")

    def test_normalize_repairs_legacy_mismatched_wire_gid(self) -> None:
        """用户已经建坏的群，重启加载时要自动修回来。"""
        group = groups_mod.create([], "66", [ALICE], no="2451090932")
        group["wire_gid"] = "d2182a70"          # 1.8.5 之前写进去的错值
        fixed = groups_mod.normalize([group])[0]
        self.assertEqual(fixed["wire_gid"], "9218adf4")

    # ---- 根因 ②：0xCC 群水位没解析 ------------------------------------

    def test_parse_group_seq_notice(self) -> None:
        from linx.net.service import parse_group_seq_notice

        self.assertEqual(parse_group_seq_notice("000000c6|12575810#\x00"), 12575810)
        self.assertEqual(parse_group_seq_notice("00000023|7258105#"), 7258105)
        self.assertEqual(parse_group_seq_notice("garbage"), 0)
        self.assertEqual(parse_group_seq_notice("\x00\x00"), 0)

    def test_0xcc_floor_lifts_next_group_seq(self) -> None:
        self.engine._note_group_seq_floor(12_575_810)
        seq = self.engine._next_group_seq("deadbeef")
        self.assertGreater(seq, 12_575_810,
                           "虚机开机 3.5 小时＝1257 万；本机刚重启只有几百万，"
                           "不抬水位群消息会被原版静默丢弃")
        self.engine._note_group_seq_floor(100)      # 只升不降
        self.assertGreater(self.engine._next_group_seq("deadbeef"), 12_575_810)

    # ---- 根因 ③：新建群根本没发邀请 -----------------------------------

    def test_creating_group_sends_invitations_and_reports_honestly(self) -> None:
        from unittest.mock import patch

        from PySide6.QtWidgets import QDialog
        from linx.ui.group_chat import create_group_via_dialog

        values = {
            "no": "2451090932", "name": "66", "members": [ALICE, BOB],
            "notice": "", "intro": "", "searchable": False,
            "pwd_owner": "", "pwd_admin": "",
        }
        notes: list[str] = []
        with patch("linx.ui.group_chat.NewGroupDialog") as dlg_cls:
            dlg_cls.return_value.exec.return_value = QDialog.Accepted
            dlg_cls.return_value.values.return_value = values
            with patch.object(self.engine, "invite_to_group",
                              return_value=(2, [])) as invite:
                group = create_group_via_dialog(self.app, notify=notes.append)
        self.assertIsNotNone(group)
        invite.assert_called_once()
        self.assertEqual(list(invite.call_args[0][1]), [ALICE, BOB])
        self.assertEqual(group["wire_gid"], "9218adf4")
        self.assertEqual(len(notes), 1)
        self.assertIn("等对方接受", notes[0], "本地建群成功 ≠ 对方已加入")
        self.assertNotIn("建群成功", notes[0])

    def test_creating_group_really_reaches_the_invite_sender(self) -> None:
        """不 patch 引擎：走完整链路，确认 C5 + C9 + C6 三份报文都发出去。

        只把 service 的两个发送方法换成记录器（占端口/上网不是这里要验的）。
        如果 ``engine.groups()`` 在落盘后找不到刚建的群，这里会立刻露馅。
        """
        from unittest.mock import patch

        from PySide6.QtWidgets import QDialog
        from linx.ui.group_chat import create_group_via_dialog

        values = {
            "no": "2451090932", "name": "66", "members": [ALICE],
            "notice": "", "intro": "", "searchable": False,
            "pwd_owner": "", "pwd_admin": "",
        }
        notes: list[str] = []
        with patch("linx.ui.group_chat.NewGroupDialog") as dlg_cls:
            dlg_cls.return_value.exec.return_value = QDialog.Accepted
            dlg_cls.return_value.values.return_value = values
            with patch.object(self.engine.service, "send_group_invite",
                              return_value=True) as invite, patch.object(
                self.engine.service, "send_group_presence",
                return_value=True) as presence:
                group = create_group_via_dialog(self.app, notify=notes.append)
        self.assertIsNotNone(group)
        self.assertEqual(invite.call_count, 2, "C5 建群 + C9 群资料")
        self.assertGreaterEqual(presence.call_count, 1, "C6 成员身份上报")
        self.assertIn("已向 1 人", notes[0])
        # 两次邀请用的是同一个 wire_gid，而且必须等于群号的十六进制
        gids = {str(call.args[1]) for call in invite.call_args_list}
        self.assertEqual(gids, {"9218adf4"})

    def test_creating_group_without_members_says_no_invitation(self) -> None:
        from unittest.mock import patch

        from PySide6.QtWidgets import QDialog
        from linx.ui.group_chat import create_group_via_dialog

        values = {
            "no": "2451090932", "name": "66", "members": [],
            "notice": "", "intro": "", "searchable": False,
            "pwd_owner": "", "pwd_admin": "",
        }
        notes: list[str] = []
        with patch("linx.ui.group_chat.NewGroupDialog") as dlg_cls:
            dlg_cls.return_value.exec.return_value = QDialog.Accepted
            dlg_cls.return_value.values.return_value = values
            with patch.object(self.engine, "invite_to_group") as invite:
                create_group_via_dialog(self.app, notify=notes.append)
        invite.assert_not_called()
        self.assertIn("对方不会收到邀请", notes[0])

    # ---- 群聊窗按原版重排（两栏 / 标题栏群号 / 格式工具条）-------------

    def test_group_chat_window_follows_original_two_column_layout(self) -> None:
        from linx.ui.group_chat import GroupChatWindow

        group = groups_mod.create(self.engine.groups(), "研发组", [ALICE],
                                  no="1729995155")
        win = GroupChatWindow(self.app, group["id"])
        self.addCleanup(win.deleteLater)
        # ★ 1.9.9：客户区 587×479 —— 原版客户区 587×518 里有 39px 是它自绘的
        #   标题栏，我们用原生标题栏，所以客户区要减掉那 39px（§2.149）。
        self.assertEqual((win.width(), win.height()), (587, 479))
        self.assertEqual(win.windowTitle(), "研发组 - 群(1729995155)")
        self.assertTrue(win._left_box.isHidden(), "原版没有左侧「我的群」列表")
        self.assertTrue(win.title_label.isHidden())
        self.assertTrue(win.members_btn.isHidden())
        self.assertEqual(len(win.format_buttons), 8,
                         "消息区与输入框之间的格式条（7 颗功能 + 回车锁）")
        # ★ 1.8.7：输入区不再写死 100px —— 显示区/输入区之间是可拖的垂直分隔条。
        self.assertEqual(win.vsplit.count(), 2)
        self.assertFalse(win.vsplit.isCollapsible(0))
        self.assertGreater(win.input_edit.minimumHeight(), 0)


class TestGroupUI187(_EngineCase):
    """1.8.7 精细对标：逐块按最新左右对照图给机器可验的判据（§2.93）。"""

    def setUp(self) -> None:
        super().setUp()
        _qapp()
        self.app = _FakeApp(self.engine, self.settings)
        self.online(ALICE, BOB)

    def _group(self, members=(ALICE, BOB)) -> dict:
        group = self.make_group(members=members)
        self.settings.chat_groups = [group]
        return group

    def _window(self, group: dict):
        from linx.ui.group_chat import GroupChatWindow

        win = GroupChatWindow(self.app, group["id"])
        self.addCleanup(win.deleteLater)
        return win

    # ---- 群日志三项整套删除，连"没实现"提示代码一起删 -----------------

    def test_group_log_buttons_and_prompt_code_are_gone(self) -> None:
        win = self._window(self._group())
        self.assertEqual(len(win.tool_buttons), 4, "只留 4 颗真能用的功能")
        tips = [b.toolTip() for b in win.tool_buttons]
        for word in ("群日志", "分享日志", "发布群日志"):
            self.assertNotIn(word, "".join(tips))
        self.assertFalse(hasattr(win, "open_group_log"), "提示用的 QMessageBox 已删")

    def test_group_menu_has_no_disabled_unimplemented_prompts(self) -> None:
        win = self._window(self._group())
        menu = win._build_group_menu()                     # noqa: SLF001
        texts = [a.text() for a in menu.actions()]
        self.assertNotIn("发布新日志…", texts)
        self.assertNotIn("群分享日志…", texts)
        self.assertIn("群文件共享…", texts)
        sub = next(a.menu() for a in menu.actions() if a.text() == "群消息设置")
        self.assertTrue(all(a.isCheckable() for a in sub.actions()),
                        "改成真实可勾选开关，不再挂『复写版没实现』提示")
        self.assertTrue(all(a.isEnabled() for a in sub.actions()))
        for a in sub.actions():
            self.assertNotIn("没实现", a.toolTip())
            self.assertNotIn("复写版", a.toolTip())

    # ---- 显示区 / 输入区可拖动、底排细节 -------------------------------

    def test_message_and_input_are_split_by_a_draggable_handle(self) -> None:
        from PySide6.QtWidgets import QSplitter

        win = self._window(self._group())
        self.assertIsInstance(win.vsplit, QSplitter)
        self.assertEqual(win.vsplit.orientation(), Qt.Vertical)
        self.assertEqual(win.vsplit.count(), 2)
        self.assertIs(win.vsplit.widget(0), win.message_view)
        win.show()
        QApplication.processEvents()
        before = win.message_view.height()
        win.vsplit.setSizes([120, 260])
        QApplication.processEvents()
        self.assertNotEqual(win.message_view.height(), before,
                            "拖动分隔条必须真的改变显示区高度")
        self.assertEqual(win.input_edit.placeholderText(), "", "原版输入区没有占位文字")
        self.assertTrue(win.status_label.isHidden(), "原版底排没有状态文字")
        self.assertIsNotNone(win.send_dropdown.menu())
        self.assertIn("发送(S)", [a.text() for a in win.send_dropdown.menu().actions()])
        self.assertNotIn("Enter 发送", "".join(
            a.text() for a in win.send_dropdown.menu().actions()
        ), "发送口铁律：Enter 只换行（§2.75）")

    def test_top_band_is_colour_and_format_bar_matches_chat_window(self) -> None:
        """顶部图标带是彩色大图标；格式条**必须和单聊窗同款单色线稿**。

        ★ 1.8.10 改判据：1.8.7 那版把格式条也做成 ``color_icon`` 的彩色小图标，
        渲染出来是一排彩色小点、悬停还没有反馈（内联样式盖掉了全局 QSS），
        用户原话「这几个按钮是来搞笑的吗」。单聊窗（用户认可的形态）用的是
        ``icons.icon(name, palette.text)`` 单色 17px / 22x22 按钮 / 悬停交给
        ``QToolButton#editIcon``，这里直接钉住这三条，别再退回彩色版本。
        """
        win = self._window(self._group())
        self.assertEqual(len(win.format_buttons), 8, "7 颗功能 + 回车锁")
        self.assertTrue(all(not b.icon().isNull() for b in win.tool_buttons),
                        "顶部图标带仍是彩色大图标")
        for btn in win.format_buttons:
            self.assertFalse(btn.icon().isNull(), "格式条每颗都要有图标")
            # ★ 1.9.11：截图那颗是「图标 + ▾」，单独一个 objectName ——
            #   两条规则（#editIcon / #editIconShot）都写了 padding: 0px。
            self.assertIn(btn.objectName(), ("editIcon", "editIconShot"),
                          "靠全局 QSS 出悬停态，别用内联样式盖掉")
            self.assertEqual(btn.iconSize(), QSize(17, 17))
            self.assertFalse(btn.styleSheet(), "不许内联 background/border")
        self.assertTrue(not win.format_lock.icon().isNull(), "格式条最右侧锁图标")

    # ---- 成员列表：纵向滚动条 + 小人图标 + 刷新按钮不裁字 ---------------

    def test_member_list_scrolls_vertically_when_crowded(self) -> None:
        from PySide6.QtGui import QFontMetrics

        many = tuple(f"192.168.7.{i}" for i in range(1, 41))
        self.online(*many)
        group = self._group(members=many)
        win = self._window(group)
        win.show()
        QApplication.processEvents()
        self.assertGreaterEqual(win.member_list.count(), 40)
        self.assertEqual(win.member_list.verticalScrollBarPolicy(),
                         Qt.ScrollBarAsNeeded)
        self.assertGreater(win.member_list.verticalScrollBar().maximum(), 0,
                           "群员多了必须能往下滚，不能显示不全")
        self.assertFalse(win.member_list.item(1).icon().isNull(),
                         "原版每行左边有一颗小人")
        need = QFontMetrics(win.refresh_members_btn.font()).horizontalAdvance(
            "刷新群成员"
        )
        self.assertGreaterEqual(win.refresh_members_btn.width(), need,
                                "按钮文字不能被裁成『刷新群成...』")

    # ---- 消息区无日期分隔线；入站群消息有「对话」链接 -------------------

    def test_group_message_view_has_no_date_divider(self) -> None:
        group = self._group()
        win = self._window(group)
        self.wire_in(WIRE_GID, "你好")
        rows = self.engine.history.recent_messages(
            groups_mod.group_session_id(group["id"])
        )
        win._on_message(rows[0])                          # noqa: SLF001
        text = win.message_view.toPlainText()
        self.assertNotIn("— 20", text, "原版群聊窗没有日期分隔行")

    def test_incoming_wire_message_has_a_chat_link(self) -> None:
        from PySide6.QtCore import QUrl
        from linx.ui.message_view import action_href

        group = self._group()
        win = self._window(group)
        self.wire_in(WIRE_GID, "你好")
        rows = self.engine.history.recent_messages(
            groups_mod.group_session_id(group["id"])
        )
        msg = rows[0]
        prefix, ip = groups_mod.parse_wire_sender(msg.note)
        self.assertEqual(ip, ALICE, "身份串里要带上发送方 IP")
        # ★ 1.9.73（§2.227）：名字取**对端表里的用户名**，不是封套里那个（登录名）
        self.assertIn("用户11(", prefix, "应该显示用户名（对端表）")
        self.assertNotIn("张三(", prefix, "封套里的名字是登录名，不能直接拿来显示")
        self.assertNotIn("DESKTOP-", prefix, "发言人串不该带机器名（§2.226）")

        got: list[str] = []
        win.chatRequested.connect(got.append)
        win._on_message(msg)                               # noqa: SLF001
        text = win.message_view.toPlainText()
        self.assertIn("对话", text)
        self.assertIn("你好", text)
        html = win.message_view.toHtml()
        self.assertIn("linxact://chat", html)
        win.message_view._on_anchor(QUrl(action_href("chat", ALICE)))  # noqa: SLF001
        self.assertEqual(got, [ALICE], "点『对话』= 打开和这位群员的单聊窗")

    def test_own_group_message_has_no_chat_link(self) -> None:
        group = self._group()
        win = self._window(group)
        self.engine.send_group_message(group["id"], "开会了")
        msg = self.engine.history.recent_messages(
            groups_mod.group_session_id(group["id"])
        )[-1]
        win._on_message(msg)                               # noqa: SLF001
        self.assertNotIn("对话", win.message_view.toPlainText())
        self.assertNotIn("linxact://chat", win.message_view.toHtml())

    def test_own_group_message_has_name_and_mac_header(self) -> None:
        """★★ 1.9.73（§2.227）：自己发的群消息也要有「名字(MAC) 时间」头。

        原版对收发用同一套消息头，只是自己那条**没有**「对话」链接。
        """
        from linx.ui.message_view import message_blocks
        from linx.ui.theme import get_palette as _palette

        group = self._group()
        ok, _ = self.engine.send_group_message(group["id"], "hi")
        self.assertTrue(ok, "群消息没发出去")
        rows = self.engine.history.recent_messages(
            groups_mod.group_session_id(group["id"])
        )
        msg = next(m for m in rows if m.direction == Direction.OUT)
        self.assertIn(self.settings.display_name, msg.note, "自己发的消息没带身份串")
        head = message_blocks(
            msg, group["name"], _palette("steel"), "我"
        )[0][1]
        self.assertIn(self.settings.display_name + "(", head)
        self.assertNotIn("linxact://chat", head, "自己的消息不该有「对话」链接")

    def test_group_wire_sender_round_trip(self) -> None:
        raw = groups_mod.group_wire_sender(
            "DESKTOP-CJHATP8", "PC", "7270fc074f17", ALICE
        )
        # ★ 1.9.72（§2.226）：原版发言人串是「名字(MAC」，**不带机器名**
        self.assertEqual(
            groups_mod.parse_wire_sender(raw),
            ("PC(7270FC074F17", ALICE),
        )
        # 老数据（≤1.9.71 存的是 HOST(NICK)(MAC）显示时收敛成新形状
        self.assertEqual(
            groups_mod.parse_wire_sender(
                "DESKTOP-CJHATP8(PC)(7270FC074F17" + groups_mod.WIRE_IP_SEP + ALICE
            ),
            ("PC(7270FC074F17", ALICE),
        )
        self.assertEqual(groups_mod.parse_wire_sender("张三"), ("张三", ""))
        # ★ 1.9.72（§2.226）：机器名不再参与，缺的是**昵称/MAC**才退回纯文本
        self.assertEqual(groups_mod.group_wire_sender("H", "张三", "", ALICE), "张三")
        self.assertEqual(groups_mod.group_wire_sender("", "", "AABBCCDDEEFF", ALICE), ALICE)

    def test_group_msg_options_are_real_switches(self) -> None:
        group = self._group()
        win = self._window(group)
        sub = next(a.menu() for a in win._build_group_menu().actions()
                   if a.text() == "群消息设置")
        block = next(a for a in sub.actions() if "阻止一切" in a.text())
        block.trigger()
        self.assertTrue(group["msg_options"]["block_all"])
        self.wire_in(WIRE_GID, "被挡掉的话")
        rows = self.engine.history.recent_messages(
            groups_mod.group_session_id(group["id"])
        )
        win._on_message(rows[0])                          # noqa: SLF001
        self.assertNotIn("被挡掉的话", win.message_view.toPlainText())


class TestGroupUI199(_EngineCase):
    """1.9.9 群聊窗逐块对标原版（§2.149）。

    ★ 起因是用户的原话：``群聊窗口一样这么垃圾，这个还是和单聊差不多的对标
    原版啊。你每样都要我一点点指出你的问题，不累吗？`` —— 所以这里给的是
    **几何/尺寸/边框**这一类"一眼就能看出歪"的机器可验判据，不再只钉文案。

    量法一律出自 ``_ref/_orig_group.png``（595×525，客户区 587×518，
    ``x3..589 / y4..521``）。
    """

    def setUp(self) -> None:
        super().setUp()
        _qapp()
        self.app = _FakeApp(self.engine, self.settings)
        self.online(ALICE, BOB)

    def _group(self, members=(ALICE, BOB)) -> dict:
        group = self.make_group(members=members)
        self.settings.chat_groups = [group]
        return group

    def _window(self, group: dict):
        from linx.ui.group_chat import GroupChatWindow

        win = GroupChatWindow(self.app, group["id"])
        self.addCleanup(win.deleteLater)
        win.show()
        QApplication.processEvents()
        return win

    def test_no_outer_margin_and_band_spans_the_whole_width(self) -> None:
        """原版四边**没有留白**，图标带通整窗宽（右上角压着「群栏目」）。"""
        from PySide6.QtWidgets import QWidget

        win = self._window(self._group())
        box = win.layout()
        self.assertEqual(box.contentsMargins().left(), 0)
        self.assertEqual(box.contentsMargins().top(), 0)
        self.assertEqual(box.contentsMargins().right(), 0)
        self.assertEqual(box.contentsMargins().bottom(), 0)
        band = win.findChild(QWidget, "groupTopBand")
        self.assertIsNotNone(band, "顶部图标带还在")
        self.assertEqual(band.width(), win.width(),
                         "图标带必须通整窗宽（上一版只覆盖左边那半）")
        self.assertEqual(band.height(), 42, "原版图标带 42px（y43..84）")
        # 上一版右上角那块空白色块（groupTopDeco）在原版里是皮肤位图，删掉。
        self.assertIsNone(win.findChild(QWidget, "groupTopDeco"))

    def test_top_band_buttons_are_not_squashed_by_global_padding(self) -> None:
        """★★ 图标被压成小点的根因：通用 ``QToolButton { padding: 4px 8px }``。

        28×28 的彩色图标落进 34×38 的按钮，被 padding 挤掉一半墨迹（16×14）。
        修法是给 ``QToolButton#groupTopTool`` 写 ``padding: 0px``，所以这里
        直接钉**皮肤里那条规则**存在且带 padding: 0px —— 删掉它图标就会缩水。
        """
        from linx.ui.theme import get_palette

        win = self._window(self._group())
        self.assertEqual(len(win.tool_buttons), 4)
        for btn in win.tool_buttons:
            self.assertEqual(btn.objectName(), "groupTopTool",
                             "必须走皮肤规则，别用内联样式盖掉悬停态")
            self.assertFalse(btn.icon().isNull())
            self.assertEqual(btn.iconSize().toTuple(), (28, 28))
            self.assertFalse(btn.styleSheet(), "不许内联 background/border")
            self.assertGreaterEqual(btn.height(), 28, "按钮不能比图标还矮")

        qss = __import__("linx.ui.theme", fromlist=["build_qss"]).build_qss(
            get_palette("steel"), "Microsoft YaHei", 9
        )
        self.assertIn("QToolButton#groupTopTool", qss)
        block = qss.split("QToolButton#groupTopTool", 1)[1].split("}", 1)[0]
        self.assertIn("padding: 0px", block,
                      "少了这条，图标墨迹会从 24×19 缩到 16×14")

    def test_right_panel_is_fixed_width_and_has_no_splitter(self) -> None:
        """原版右栏**定宽 179**、一根 1px 竖线到底，没有可拖的分栏条。"""
        from PySide6.QtWidgets import QSplitter, QWidget

        win = self._window(self._group())
        panel = win.findChild(QWidget, "groupColumn")
        self.assertIsNotNone(panel)
        self.assertEqual(panel.width(), 179, "原版 x411..589 = 179")
        self.assertEqual(
            [s for s in win.findChildren(QSplitter) if s.orientation() == Qt.Horizontal],
            [],
            "原版左右两栏之间只有一根 1px 竖线，没有可拖的横向分栏条",
        )
        # 窗口拉宽，右栏不该跟着长
        before = panel.width()
        win.resize(win.width() + 200, win.height())
        QApplication.processEvents()
        self.assertEqual(panel.width(), before, "多出来的宽度全给消息区")
        # 成员行尾是 IP，原版**常显**底部横向滚动条
        self.assertEqual(win.member_list.horizontalScrollBarPolicy(),
                         Qt.ScrollBarAlwaysOn)

    def test_footer_has_exactly_two_buttons_side_by_side(self) -> None:
        """原版底排两颗：``关闭(C)`` + ``发送(S)▾``（不是三件套）。

        ★ 上一版是「关闭 + 发送 + 一颗独立小箭头」，箭头被挤到窗体最右边，
        用户看到的就是"发送旁边有个莫名其妙的小三角"。这里钉死：
        只有两颗、等高、同基线、右边缘贴住左半窗、下拉菜单挂在发送那颗上。
        """
        from PySide6.QtWidgets import QPushButton, QToolButton

        win = self._window(self._group())
        close_btn, send_btn = win.close_btn, win.send_btn
        for btn in (close_btn, send_btn):
            self.assertEqual(btn.objectName(), "chatAction",
                             "走皮肤里那套系统浅灰按钮，别自起名字（会丢边框）")
        self.assertEqual(send_btn.height(), close_btn.height(), "两颗必须等高")
        self.assertEqual(send_btn.y(), close_btn.y(), "两颗必须同基线")
        self.assertGreaterEqual(close_btn.width(), 50, "原版实测 50px")
        self.assertGreaterEqual(send_btn.width(), 68, "原版实测 68px（含箭头）")
        foot = close_btn.parentWidget()
        self.assertEqual(foot.height(), 22, "原版底排 22px（y500..521）")
        for btn in (close_btn, send_btn):
            self.assertLessEqual(btn.y() + btn.height(), foot.height(),
                                 "按钮底边不能被底条裁掉一条")
        # 发送那颗自带下拉箭头（原版就是一颗），菜单仍要能拉出来
        self.assertIsInstance(send_btn, QToolButton)
        self.assertEqual(send_btn.popupMode(), QToolButton.MenuButtonPopup)
        self.assertIs(win.send_dropdown, send_btn, "旧名 send_dropdown 指向同一颗")
        self.assertIn("发送(S)", [a.text() for a in win.send_dropdown.menu().actions()])
        # 底排里就这两颗按钮（status 是隐藏的 QLabel，不算）
        buttons = [w for w in foot.findChildren(QPushButton) + foot.findChildren(QToolButton)
                   if w.isVisibleTo(foot)]
        self.assertEqual(len(buttons), 2, f"底排多了按钮：{[b.text() for b in buttons]}")

    def test_format_bar_icons_are_drawn_at_full_size(self) -> None:
        """★ 真抓渲染：格式条那排图标必须真的画出来，不能是一排小点。

        根因与顶部图标带同一个：``QToolButton#editIcon`` 原来只有
        ``QWidget#inputPanel …`` / ``QWidget#multiTools …`` 两条**带祖先**的规则，
        群聊窗的格式条挂在 ``#groupFormatBar`` 上 ⇒ 祖先不匹配 ⇒ 落到通用规则
        ``padding: 4px 8px`` ⇒ 22×22 的按钮里 17px 图标只画得出 **6×6**，
        用户看到的就是一排小点（``红框部分做的个啥？``）。

        这里不信 ``iconSize()``（它一直报 17×17，照样被压小），直接
        ``grab()`` 整窗后按按钮矩形数**深色墨迹**的包围盒。

        ⚠️ **必须真窗口平台**：``offscreen`` 下实测这条规则有没有都一样
        （量出来 14×14），抓不到这个 bug —— 与 ``test_window_title`` 同一条
        经验：涉及**真实字体/原生绘制**的判据，offscreen 全部不可信。
        """
        from PySide6.QtGui import QColor

        if os.name != "nt" or os.environ.get("QT_QPA_PLATFORM", "") != "windows":
            self.skipTest("需要真窗口平台（offscreen 下量不出图标被压小）")

        win = self._window(self._group())
        btn = win.format_buttons[1]          # 笑脸：圆形图元，墨迹方正好量
        point = btn.mapTo(win, btn.rect().topLeft())
        image = win.grab().toImage()
        self.assertFalse(image.isNull())
        xs: list[int] = []
        ys: list[int] = []
        for y in range(max(0, point.y()), min(image.height(), point.y() + btn.height())):
            for x in range(max(0, point.x()), min(image.width(), point.x() + btn.width())):
                if QColor(image.pixelColor(x, y)).lightness() < 140:
                    xs.append(x)
                    ys.append(y)
        self.assertTrue(xs, "格式条按钮里一个墨迹像素都没有（图标根本没画）")
        width = max(xs) - min(xs) + 1
        height = max(ys) - min(ys) + 1
        self.assertGreaterEqual(width, 10, f"图标被压扁了，墨迹只有 {width}px 宽")
        self.assertGreaterEqual(height, 10, f"图标被压扁了，墨迹只有 {height}px 高")

    def test_screenshot_button_and_its_two_item_menu(self) -> None:
        """原版格式条第 3 颗是**截图**，旁边有个**独立**的小箭头拉出
        「隐藏/显示当前窗口」。

        用户 2026-11-21：`群聊怎么没有截图按钮？`（附原版截图，红框圈着那颗
        显示器图标 + 展开的两项菜单）。两项文案照原版**逐字**抄。

        ★ 1.9.32（§2.175）**需求变更**：原来这里是 ``MenuButtonPopup``（在
        同一颗按钮里给箭头切走一块），用户明确否掉 —— `这个选项不是在原截图
        图标上分出一部分实现的，是单独的一个下拉箭头`。现在是**两颗控件**：
        ``shot_btn``（剪刀，点一下直接截图）+ ``shot_arrow``（小 ▾ 拉菜单）。
        """
        from PySide6.QtWidgets import QToolButton

        win = self._window(self._group())
        btn = win.shot_btn
        self.assertIsInstance(btn, QToolButton)
        self.assertNotEqual(btn.popupMode(), QToolButton.MenuButtonPopup,
                            "箭头不许再嵌在图标按钮里")
        self.assertIsNone(btn.menu(), "菜单挂到剪刀上了，应该挂在独立的 ▾ 上")
        arrow = win.shot_arrow
        self.assertIsInstance(arrow, QToolButton)
        # ★ 1.9.33（§2.177）：**不许** setMenu + InstantPopup —— Qt 会在右下角
        #   补画一个系统小三角，并把 14px 的自绘 ▾ 压成 ~9px（用户：「剪刀出来了，
        #   小箭头呢？」）。改成点一下手动 exec，菜单从 ``_shot_menu`` 取。
        self.assertIsNone(arrow.menu(), "又挂回 setMenu 了，系统小三角会盖在图下")
        menu = win._shot_menu
        self.assertIsNotNone(menu)
        self.assertEqual(
            [a.text() for a in menu.actions()],
            ["截图时隐藏当前窗口", "截图时显示当前窗口"],
        )
        self.assertTrue(all(a.isCheckable() for a in menu.actions()))
        # 勾选互斥，且写进**与主窗共用**的那个开关
        win.shot_hide_action.trigger()
        self.assertTrue(self.settings.screenshot_hide_window)
        win.shot_show_action.trigger()
        self.assertFalse(self.settings.screenshot_hide_window)
        # 外部（主窗设置页）改了，重新拉菜单也要对得上
        win.shot_hide_action.trigger()
        self.assertTrue(win.shot_hide_action.isChecked())
        self.assertFalse(win.shot_show_action.isChecked())

    def test_screenshot_button_really_starts_a_capture(self) -> None:
        """★ 假按钮判据：点一下必须真的调到 app 的截图入口，并交回回调。

        ★★ 1.9.13（§2.153）：这个假入口以前写成 ``lambda cb, parent=None`` ——
        **签名太松**，于是 ``_pick_screenshot`` 里少传一个 ``hide_window``
        也照样通过。真实事故是同一个文件里 ``_pick_screenshot`` 被**定义了
        两遍**（后一个旧的 2 参数版本生效），表现就是"选了隐藏窗口，群聊窗
        照样不藏"。所以这里必须逐参数核对，并且断言藏的是**群聊窗自己**。
        """
        calls: list = []

        def fake_start(callback, parent=None, hide_window=None):
            calls.append((callback, parent, hide_window))
            return True

        self.app.start_screenshot = fake_start
        win = self._window(self._group())
        win._pick_screenshot()                              # noqa: SLF001
        self.assertEqual(len(calls), 1, "截图入口没被调用 —— 又是个假按钮")
        callback, parent, hide = calls[0]
        self.assertTrue(callable(callback))
        self.assertIs(parent, win, "遮罩属主要是群聊窗")
        self.assertIs(hide, win, "「隐藏当前窗口」必须藏群聊窗，不能藏主窗")

    # -- 1.9.15/1.9.16 截图进输入框 + 点发送真能发出去 ----------------------

    def _png(self, name: str = "shot.png") -> str:
        from PySide6.QtGui import QImage

        image = QImage(24, 18, QImage.Format_RGB32)
        image.fill(0xFFFFFFFF)
        path = os.path.join(self.tmp.name, name)
        self.assertTrue(image.save(path))
        return path

    def _image_blocks(self, win) -> int:
        """输入框里真正画出来的图片块个数（用户要"看得见"就得是它）。"""
        count = 0
        block = win.input_edit.document().begin()
        while block.isValid():
            frag = block.begin()
            while not frag.atEnd():
                if frag.fragment().isValid() and frag.fragment().charFormat().isImageFormat():
                    count += 1
                frag += 1
            block = block.next()
        return count

    def test_screenshot_is_inserted_into_the_input_box(self) -> None:
        """★ 用户：`直接照搬单聊窗的截图效果`。图插进输入框、且没被直接发走。"""
        win = self._window(self._group())
        path = self._png()
        win._queue_screenshot(path)                          # noqa: SLF001
        self.assertEqual(win.pending_image_count(), 1, "截图没进待发送队列")
        self.assertEqual(self._image_blocks(win), 1, "输入框里没有图 —— 用户要看得见")
        self.assertEqual(win.input_edit.toPlainText().replace("\ufffc", "").strip(), "",
                         "只带图，不该冒出一串占位符")
        self.assertEqual(win.app.image_calls, [], "截图不该在后台偷偷发走")
        self.assertEqual(win.app.group_image_calls, [], "截图不该在后台偷偷发走")

    def test_send_current_sends_pending_screenshot_to_the_group(self) -> None:
        """★ 用户：`发群里原版看不到，同时还收到了单聊信息`（§2.157）。

        群聊发图必须走 ``send_group_image``（群通道 ``0x400023`` 占位 +
        ``0xC0`` 分块）。1.9.16 用 ``send_image`` 逐人发**单聊图**，原版群窗
        没有槽位 ⇒ 什么都看不见，只在单聊窗收到一张图 —— 两个报错同源。
        """
        files: list = []
        win = self._window(self._group())
        win._send_paths_to_members = lambda paths: files.append(list(paths)) or (0, 0)  # noqa: SLF001
        path = self._png()
        win._queue_screenshot(path)                          # noqa: SLF001
        win.send_current()                                   # 只发图、不带文字
        # ★ 1.9.44（§2.196）：群图改后台线程发，结果要等它收尾（否则跑的是
        #   "还没发完"的中间态，断言全是假的）。
        self.assertTrue(win.wait_pending_image_send(), "后台群图发送没收尾")
        self.assertEqual(win.app.group_image_calls, [(win._group_id, path)],  # noqa: SLF001
                         "截图没走群图片通道")
        self.assertEqual(win.app.image_calls, [], "不许再逐人发单聊图片")
        self.assertEqual(win.app.text_calls, [], "不许把图片降级成单聊文字")
        self.assertEqual(files, [], "不该再退化成文件传输")
        self.assertEqual(win.pending_image_count(), 0, "发完要清空待发送")
        self.assertEqual(win.input_edit.toPlainText(), "", "发完输入框要清空")
        # ★ 1.9.18（§2.158）：用户「群发截图不要显示这个」—— 成功时**不许**
        #   再浮「截图已发到群（1 张 / 发往 2 个成员）」红字。结果只写日志、
        #   状态栏留文本；红字浮层是失败专用。
        self.assertFalse(win.send_hint.isVisible(), "发送成功不该弹红字提示")
        self.assertIn("截图已发到群", win.status_label.text())

    def test_success_clears_a_previous_failure_hint(self) -> None:
        """上次失败留下的红字，下次发成功必须立刻收掉（§2.158 真实场景）。

        用户先发失败（红字出现），再补发成功；若只判断「本次不 show」，
        上一条红字会一直挂在窗上，看上去还是「成功也显示这个」。
        """
        win = self._window(self._group())
        win._show_send_hint("群通道不可用", warn=True)        # noqa: SLF001
        QApplication.processEvents()
        self.assertTrue(win.send_hint.isVisible(), "失败提示本来该可见")
        win._queue_screenshot(self._png())                   # noqa: SLF001
        win.send_current()
        self.assertTrue(win.wait_pending_image_send(), "后台群图发送没收尾")
        QApplication.processEvents()
        self.assertFalse(win.send_hint.isVisible(), "成功后旧红字没收掉")
        self.assertFalse(win._hint_timer.isActive(),         # noqa: SLF001
                         "定时器还挂着，6 秒后会把红字再处理一遍")

    def test_text_and_screenshot_go_out_together(self) -> None:
        """带一句话 + 一张图：文字组播、图走群图通道，两样都不许降级单聊。"""
        texts: list = []
        win = self._window(self._group())
        win.app.engine.send_group_message = lambda gid, text: texts.append(text) or (1, [])
        path = self._png()
        win._queue_screenshot(path)                          # noqa: SLF001
        win.input_edit.insertPlainText("看这张")
        win.send_current()
        self.assertTrue(win.wait_pending_image_send(), "后台群图发送没收尾")
        self.assertEqual(texts, ["看这张"], "文字没发出去（或把占位符一起发了）")
        self.assertEqual(win.app.group_image_calls, [(win._group_id, path)])  # noqa: SLF001
        self.assertEqual(win.app.image_calls, [], "不许把群图降级成单聊图")
        # ★ 1.9.46：图发完后提示会被图那条覆盖（成功只进日志）。文字**确实**
        #   走了群通道由上面那行 texts 断言，这里只断言收尾提示落在图上。
        self.assertIn("截图已发到群", win.status_label.text())

    def test_multicast_failure_never_degrades_to_private_chat(self) -> None:
        """★ 组播失败**不许**逐人私聊兜底（§2.157 撤掉 1.9.16 的错误方向）。

        悄悄把群消息降级成单聊，用户会在单聊窗里凭空收到消息，而且完全
        看不出这是群聊发的 —— 比明着失败更难查。正确行为：如实报错、
        保留输入供重试。
        """
        win = self._window(self._group())
        win.app.engine.send_group_message = lambda gid, text: (0, [])
        win.input_edit.setPlainText("开会了")
        win.send_current()
        self.assertEqual(win.app.text_calls, [], "组播失败不许逐人发私聊")
        self.assertEqual(win.app.image_calls, [], "组播失败不许逐人发私聊图")
        self.assertIn("群通道不可用", win.status_label.text())
        self.assertIn("开会了", win.input_edit.toPlainText(), "没发出去就要保留内容")

    def test_partial_success_keeps_unsent_text_and_does_not_resend_image(self) -> None:
        """文字组播失败、图却发出去 ⇒ 文字保留、图从队列摘掉（§2.157 探针 C）。

        1.9.17 的探针抓到过：只要"有一条通道成功"就 clear()，用户那句
        没发出去的话会凭空消失。重试时也不许把已经发过的图再发一遍。
        """
        win = self._window(self._group())
        win.app.engine.send_group_message = lambda gid, text: (0, [])
        path = self._png()
        win._queue_screenshot(path)                          # noqa: SLF001
        win.input_edit.insertPlainText("开会了")
        win.send_current()
        self.assertTrue(win.wait_pending_image_send(), "后台群图发送没收尾")
        self.assertIn("开会了", win.input_edit.toPlainText(), "没发出去的文字被清掉了")
        self.assertEqual(win.pending_image_count(), 0, "已发出的图要从队列摘掉")
        self.assertIn("可重试", win.status_label.text())
        # ★ 静音只针对「全成功」：文字没发出去必须继续给可见红字（§2.158）
        self.assertTrue(win.send_hint.isVisible(), "部分成功也要让用户看见失败原因")

        sent: list = []
        win.app.engine.send_group_message = lambda gid, text: sent.append(text) or (1, [])
        win.send_current()
        self.assertEqual(sent, ["开会了"], "重试要补发文字")
        self.assertEqual(len(win.app.group_image_calls), 1, "重试不该重发图")
        self.assertEqual(win.input_edit.toPlainText(), "", "全成功后要清空")

    def test_all_channels_fail_keeps_input_and_shows_a_visible_hint(self) -> None:
        """全失败：内容保留供重试 + 红字提示可见（以前是彻底静默）。"""
        win = self._window(self._group())
        win.app.is_online = lambda ip: False                 # noqa: SLF001
        win.app.engine.send_group_message = lambda gid, text: (0, [])
        win.app.group_image_result = (0, [])
        path = self._png()
        win._queue_screenshot(path)                          # noqa: SLF001
        win.input_edit.insertPlainText("别丢")
        win.send_current()
        self.assertTrue(win.wait_pending_image_send(), "后台群图发送没收尾")
        self.assertEqual(win.pending_image_count(), 1, "全失败时不能清掉待发送")
        self.assertIn("别丢", win.input_edit.toPlainText(), "全失败时不能清掉文字")
        self.assertTrue(win.send_hint.isVisible(), "失败原因必须让用户看见")
        self.assertIn("没发出去", win.status_label.text())
        self.assertEqual(win.app.text_calls, [], "全失败也不许偷偷降级单聊")

    def test_clicking_the_current_group_keeps_pending_image(self) -> None:
        """点当前群 / 列表刷新不该把还没发的截图悄悄清掉。"""
        win = self._window(self._group())
        win._queue_screenshot(self._png())                   # noqa: SLF001
        current_id = win._group_id                           # noqa: SLF001
        win.select_group(current_id)
        self.assertEqual(win.pending_image_count(), 1, "点当前群把待发送图清掉了")
        self.assertEqual(self._image_blocks(win), 1, "点当前群把输入框里的图清掉了")

    def test_group_image_send_does_not_block_the_ui_thread(self) -> None:
        """★ 1.9.44（§2.196）：群图**不许**在 UI 线程上慢慢发。

        1.9.43 把节奏对齐原版（218ms/块）之后，36 块的截图要发 ~8 秒。这段
        时间若留在主线程，点完「发送」整个窗口七八秒不响应 —— 用户判定"没
        发出去"，接着连点，于是又变成同一张图发好几遍（"爆了好几次错发送
        不了"就是这个形态）。
        """
        win = self._window(self._group())
        calls: list[str] = []

        def slow(group_id: str, path: str):
            calls.append(path)
            time.sleep(0.3)                 # 假装在按 218ms/块 慢慢发
            return (1, [ALICE, BOB])

        win.app.send_group_image = slow
        win._queue_screenshot(self._png())                   # noqa: SLF001
        started = time.monotonic()
        win.send_current()
        elapsed = time.monotonic() - started
        self.assertLess(
            elapsed, 0.15,
            f"发送把界面卡了 {elapsed:.2f} 秒 —— 群图必须走后台线程",
        )
        self.assertTrue(win.wait_pending_image_send(), "后台发送没在超时前收尾")
        self.assertEqual(len(calls), 1, "后台线程没真的发出去")
        self.assertIn("截图已发到群", win.status_label.text())
        self.assertEqual(win.pending_image_count(), 0, "发完要清空待发送")
        self.assertEqual(win.input_edit.toPlainText(), "", "发完输入框要清空")

    def test_sending_does_not_lock_the_input_box(self) -> None:
        """★★ 1.9.46（§2.199）：发送期间**输入区立刻腾空**，可以接着发消息。

        1.9.44 的做法是"上一张没发完就拒绝下一句"，而那张图要发到发完才清空
        （218ms × N 块）—— 用户报障「稍微大点的图全卡在消息编辑区半天没法
        发送新消息」。现在图一进队列就从输入区摘走，输入区随时可用。

        同时钉住"连点不会把同一张图发两遍"：图已摘走，第二下没有图可发。
        """
        win = self._window(self._group())
        calls: list[str] = []
        texts: list[str] = []
        gate = threading.Event()

        def holding(group_id: str, path: str):
            calls.append(path)
            gate.wait(5.0)                  # 卡住第一张，模拟"正在发"
            return (1, [ALICE, BOB])

        win.app.send_group_image = holding
        win.app.engine.send_group_message = (
            lambda gid, text: texts.append(text) or (1, [])
        )
        win._queue_screenshot(self._png())                   # noqa: SLF001
        win.send_current()
        deadline = time.monotonic() + 5.0
        while not calls and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.005)
        self.assertEqual(len(calls), 1, "后台线程没真的发出去")

        # ★ 图已经从输入区摘走 ⇒ 用户马上能说话
        self.assertEqual(win.pending_image_count(), 0, "图没从输入区摘走")
        self.assertEqual(
            win.input_edit.toPlainText().strip(), "", "输入框没腾空"
        )
        win.input_edit.insertPlainText("图还在发，我先说句话")
        win.send_current()
        self.assertEqual(texts, ["图还在发，我先说句话"], "发送期间新消息发不出去")
        self.assertEqual(len(calls), 1, "★★ 连点把同一张图发了两遍")

        gate.set()
        self.assertTrue(win.wait_pending_image_send(), "后台发送没收尾")
        self.assertIn("截图已发到群", win.status_label.text())

    def test_send_hint_does_not_shift_footer_buttons(self) -> None:
        """提示是浮层，不能挤动底排「关闭 / 发送」（原版像素，§2.149）。"""
        win = self._window(self._group())
        before = (win.close_btn.geometry().getRect(), win.send_btn.geometry().getRect())
        win._show_send_hint("测试提示", warn=True)             # noqa: SLF001
        QApplication.processEvents()
        after = (win.close_btn.geometry().getRect(), win.send_btn.geometry().getRect())
        self.assertEqual(after, before, "提示把底排按钮挤歪了")
        self.assertTrue(win.send_hint.isVisible())

    def test_switching_group_drops_pending_screenshots(self) -> None:
        """待发送的图属于上一个群，切群必须清掉，免得发错群。"""
        win = self._window(self._group())
        other = self.make_group(name="另一个群", members=(ALICE, BOB))
        self.settings.chat_groups = list(self.settings.chat_groups) + [other]
        win._queue_screenshot(self._png())                   # noqa: SLF001
        self.assertEqual(win.pending_image_count(), 1)
        win.select_group(other["id"])
        self.assertEqual(win.pending_image_count(), 0, "切群后还留着上一群的截图")
        self.assertEqual(win.input_edit.toPlainText(), "", "切群后输入框里的图要清掉")

    def test_message_area_and_input_strip_heights(self) -> None:
        """消息区 / 格式条+输入区 / 底排的高度都在原版那几个数上。"""
        win = self._window(self._group())
        # 原版：消息区 y85..391、格式条 392..421、输入 422..499、底排 500..521。
        self.assertGreaterEqual(win.message_view.height(), 300, "消息区至少 300px")
        self.assertGreaterEqual(win.input_edit.height(), 78 - 2, "输入区 78px")
        self.assertEqual(win.close_btn.parentWidget().height(), 22)
        # 消息区 + 下半 ≈ 原版 437（437 = 521-85+1）
        self.assertAlmostEqual(win.message_view.height(), 307, delta=8)


class TestGroupShareWire187(_EngineCase):
    """1.8.7 群共享清单：0x9A 请求 / 0xAC 清单，双向可见（§2.93）。"""

    def setUp(self) -> None:
        super().setUp()
        _qapp()
        self.app = _FakeApp(self.engine, self.settings)
        self.online(ALICE, BOB)

    def _group(self) -> dict:
        group = self.make_group(members=(ALICE, BOB))
        group["share_entries"] = [
            {"name": "本机.txt", "kind": "文件", "size": "1 KB",
             "mtime": "2026-11-06 22:00", "downs": "0", "from": "我",
             "path": "C:/tmp/本机.txt"}
        ]
        self.settings.chat_groups = [group]
        return group

    # ---- 协议层 ---------------------------------------------------------

    def test_group_share_text_round_trip_with_chinese(self) -> None:
        entries = [{"name": "报告.pdf", "kind": "文件", "size": "2.0 KB",
                    "mtime": "2026-11-06 22:00", "downs": "0",
                    "from": "我", "path": "C:/报告.pdf"}]
        text = gmsg.build_group_share_text(entries)
        self.assertTrue(all(ord(c) < 128 for c in text), "载荷必须纯 ASCII")
        back = gmsg.parse_group_share_text(text)
        self.assertEqual(back[0]["name"], "报告.pdf")
        self.assertEqual(back[0]["path"], "C:/报告.pdf")
        self.assertIsNone(gmsg.parse_group_share_text("别的正文"),
                          "原版二进制清单不能误当成本版 JSON")

    def test_group_share_datagrams_parse_back(self) -> None:
        req = gmsg.build_group_share_datagram(
            "n", "h", "AABBCCDDEEFF", WIRE_GID, 123, request=True
        )
        msg = gmsg.parse_datagram(req)
        self.assertEqual(msg.command, gmsg.CMD_GROUP_SHARE_REQ)
        self.assertEqual((msg.gid, msg.seq), (WIRE_GID, 123))
        self.assertEqual(msg.kind, "share", "1.8.8 起群共享走自己的明文解析")
        self.assertEqual(req and gmsg.group_command_of(req),
                         gmsg.CMD_GROUP_SHARE_REQ)
        lst = gmsg.build_group_share_datagram(
            "n", "h", "AABBCCDDEEFF", WIRE_GID, 124, [{"name": "a.txt"}]
        )
        msg2 = gmsg.parse_datagram(lst)
        self.assertEqual(msg2.command, gmsg.CMD_GROUP_SHARE_LIST)
        self.assertEqual(gmsg.parse_group_share_text(msg2.text)[0]["name"], "a.txt")

    def test_share_answer_payload_round_trip(self) -> None:
        """★ 1.8.15（§2.103）：``0x9B`` 的明文是 ``<gid>**<清单>``。

        反汇编出处：``0x9A`` 的处理器 ``0x6fd6f7`` 用格式串 ``0xe8a170``
        （UTF-16 ``%08x**%s``）拼载荷，``0x9B`` 的处理器用 UTF-16 ``**``
        （``0xe89948``）拆。**没有** ``QUNMSGMARK`` 头，也没有 ``_seq``。
        """
        payload = gmsg.build_share_answer_payload(WIRE_GID, "FQGS1#[]")
        self.assertEqual(payload, WIRE_GID + "**FQGS1#[]")
        self.assertEqual(
            gmsg.parse_share_answer_payload(payload), (WIRE_GID, "FQGS1#[]")
        )
        # 原版按整数 ``%08x`` 格式化 ⇒ 小写、补足 8 位
        self.assertEqual(
            gmsg.build_share_answer_payload("AB12", "x"), "0000ab12**x"
        )
        with self.assertRaises(ValueError):
            gmsg.parse_share_answer_payload(b"QUNMSGMARK#4422a61d#")

    def test_group_share_answer_datagram_is_0x9b(self) -> None:
        """★ 原版 ``0x9A`` 的答复是 ``0x9B`` —— 过去发 ``0xAC`` 等于没回（§2.103）。"""
        raw = gmsg.build_group_share_datagram(
            "n", "h", "AABBCCDDEEFF", WIRE_GID, 7,
            [{"name": "a.txt"}], answer=True,
        )
        self.assertEqual(gmsg.CMD_GROUP_SHARE_ANSWER, 0x9B)
        self.assertEqual(gmsg.group_command_of(raw), 0x9B)
        msg = gmsg.parse_datagram(raw)
        self.assertIsNotNone(msg, "自己发的 0x9B 必须能解回来")
        self.assertEqual((msg.command, msg.gid, msg.kind), (0x9B, WIRE_GID, "share"))
        # ★ 1.8.25（§2.114）：正文改成**原版格式**（UTF-16 + `%d::%s::…` + `||`），
        #   不再是本版的 `FQGS1#` JSON —— 原版只认它自己那套。
        self.assertIsNone(
            gmsg.parse_group_share_text(msg.text),
            "0x9B 不该再发本版的 FQGS1 正文",
        )
        native = gmsg.parse_share_items(msg.text)
        self.assertIsNotNone(native)
        self.assertEqual(native[0]["name"], "a.txt")
        self.assertFalse(
            msg.plain.startswith(b"QUNMSGMARK"), "0x9B 没有 QUNMSGMARK 头"
        )
        # 默认（不带 answer=True）仍然是 0xAC，语义为"要群资料"
        old = gmsg.build_group_share_datagram(
            "n", "h", "AABBCCDDEEFF", WIRE_GID, 7, [{"name": "a.txt"}]
        )
        self.assertEqual(gmsg.group_command_of(old), gmsg.CMD_GROUP_SHARE_LIST)

    @staticmethod
    def _original_share_datagram(plain: bytes, cmd: int,
                                 mac: str = "112233445566") -> bytes:
        """按原版形状手搓一条群共享报文（**不经过本版构包函数**）。"""
        cipher = gmsg.encrypt_payload(mac.encode("ascii"), plain)
        ver = gmsg._ver_segment(mac, len(cipher))            # noqa: SLF001
        head = "%s:%d:%s:%s:%d:" % (ver, 999, "PC", "HOST", cmd)
        return head.encode("gbk") + cipher

    def test_original_0xac_without_seq_is_parsed_and_kept(self) -> None:
        """★ 1.8.8：原版 ``0xAC`` 的头是 ``QUNMSGMARK#<gid>#``（**没有 _seq**）。

        Ghidra 21981 ``item.add`` 构造点写死 ``"%s#%08x#"``。1.8.7 把它丢给
        群聊消息的 ``parse_plaintext()``（硬性要求 ``<gid>_<seq>``），整包被判
        成 ``None`` → "不是群消息" → 清单 100% 静默丢失，连样本都没留下。
        """
        plain = (b"QUNMSGMARK#" + WIRE_GID.encode("ascii") + b"#"
                 + bytes(range(40)) + b"\x00")
        raw = self._original_share_datagram(plain, gmsg.CMD_GROUP_SHARE_LIST)
        self.assertEqual(gmsg.group_command_of(raw),
                         gmsg.CMD_GROUP_SHARE_LIST, "不解密也要能认出命令号")
        msg = gmsg.parse_datagram(raw)
        self.assertIsNotNone(msg, "原版 0xAC 不能再被判成『不是群消息』")
        self.assertEqual((msg.gid, msg.seq, msg.kind), (WIRE_GID, 0, "share"))
        self.assertEqual(msg.plain, plain, "原版二进制清单要完整留着，别转成 str")
        # 群聊消息的解析不能被这次改动带坏
        chat = gmsg.build_datagram("n", "h", "112233445566", WIRE_GID,
                                   777, "正常群消息")
        self.assertEqual(gmsg.parse_datagram(chat).text, "正常群消息")

    def test_original_0x9b_answer_reaches_engine(self) -> None:
        """★ 1.8.15（§2.103）：原版对 ``0x9A`` 的答复是 ``0x9B``，必须分流给引擎。

        过去我们只认 ``0xAC``，原版回的 ``0x9B`` 会一路走到
        "命令号不是群文本就丢"，现象是"群共享窗永远只有自己那一列"。
        """
        plain = gmsg.build_share_answer_payload(
            WIRE_GID, gmsg.build_group_share_text([{"name": "远端.txt"}])
        ).encode("gbk")
        raw = self._original_share_datagram(plain, gmsg.CMD_GROUP_SHARE_ANSWER)
        svc = self.engine.service
        svc._group_mac = "FFFFFFFFFFFF"                      # noqa: SLF001
        got: list[tuple] = []
        svc.on_group_share_list = lambda gid, mac, ip, text: got.append(
            (gid, mac, ip, text)
        )
        svc._on_group_datagram(raw, (ALICE, 2425))          # noqa: SLF001
        self.assertEqual(len(got), 1, "0x9B 必须走到 on_group_share_list")
        gid, mac, ip, text = got[0]
        self.assertEqual((gid, mac, ip), (WIRE_GID, "112233445566", ALICE))
        self.assertEqual(gmsg.parse_group_share_text(text)[0]["name"], "远端.txt")

    def test_undecryptable_0x9a_still_gets_a_blind_0x9b(self) -> None:
        """★ 1.8.16（§2.104）：**解不开**的原版 0x9A 也要盲答一份 0x9B。

        原版用本机一个不透明字段当 Blowfish 密钥（不在报文里），我们永远解不出
        gid。但"它想看清单"这个意图从命令号就看得出来，而我们**发的** 0x9B
        用的是自己 MAC（封套第 3 段写着），对端解得开。所以不再要求解密成功。
        """
        # 随手搓一段**不是本版密钥加密的**密文 —— 解出来必然是垃圾
        cipher = bytes(range(32))
        ver = gmsg._ver_segment("AABBCCDDEEFF", len(cipher))   # noqa: SLF001
        head = "%s:999:PC:HOST:%d:" % (ver, gmsg.CMD_GROUP_SHARE_REQ)
        raw = head.encode("gbk") + cipher
        self.assertIsNone(gmsg.parse_datagram(raw), "这段密文本来就解不开")

        group = self._group()
        answered: list[tuple] = []
        self.engine.service.send_group_share_list = (
            lambda gid, seq, entries, ip="", *, multicast=True:
            answered.append((gid, ip, multicast)) or True
        )
        self.engine.service._on_group_datagram(raw, (ALICE, 2425))  # noqa: SLF001
        self.assertEqual(
            answered, [(WIRE_GID, ALICE, False)],
            "要单播答给发请求的那台机器，且只答它所属的群",
        )
        # 节流：10 秒内同一对端只答一次（原版点一次刷新会连发好几条）
        self.engine.service._on_group_datagram(raw, (ALICE, 2425))  # noqa: SLF001
        self.assertEqual(len(answered), 1, "同一对端 5 秒内不重复答")

    def test_original_0xac_is_dumped_for_forensics(self) -> None:
        """解不开的原版清单：UDP 原件 + 解密后明文**都要**落盘（§2.94）。"""
        import linx.store.config as cfg

        folder = os.path.join(self.tmp.name, "caps")
        plain = (b"QUNMSGMARK#" + WIRE_GID.encode("ascii") + b"#"
                 + b"\x01\x02\x03\x04" * 8 + b"\x00")
        raw = self._original_share_datagram(plain, gmsg.CMD_GROUP_SHARE_LIST)
        svc = self.engine.service
        svc._group_mac = "FFFFFFFFFFFF"                      # noqa: SLF001
        got: list[tuple] = []
        svc.on_group_share_list = lambda gid, mac, ip, text: got.append(
            (gid, ip, text)
        )
        with patch.object(cfg, "data_dir", return_value=folder):
            svc._on_group_datagram(raw, (ALICE, 2425))      # noqa: SLF001
        self.assertEqual(len(got), 1, "分流仍然要走到引擎")
        self.assertEqual(got[0][0], WIRE_GID)
        saved = os.listdir(os.path.join(folder, "unknown_cmd"))
        self.assertTrue(any("0x00AC" in n for n in saved),
                        f"UDP 原件没落盘：{saved}")
        names = [n for n in saved if n.startswith("GROUPSHARE_PLAIN")]
        self.assertEqual(len(names), 1, f"解密明文没落盘：{saved}")
        with open(os.path.join(folder, "unknown_cmd", names[0]), "rb") as fh:
            self.assertEqual(fh.read(), plain)

    def test_capture_all_keeps_every_datagram_not_just_unknown(self) -> None:
        """``LINX_CAPTURE=1``：**不挑命令**逐条留原件（§2.96）。

        为什么单独立这条：``_dump_unknown`` 只存"还不认识的命令"，而群共享
        清单很可能搭在已经认识的命令（0x94/0x95 等）上 —— 那些一条都不会落盘，
        取证时只能看见 0x9A/0xAC 两个壳子。这个开关就是补那个盲区。
        """
        import linx.store.config as cfg

        folder = os.path.join(self.tmp.name, "caps_all")
        svc = self.engine.service
        svc._capture_all = True                               # noqa: SLF001
        svc._capture_seq = 0                                  # noqa: SLF001
        chat = gmsg.build_datagram("n", "h", "112233445566", WIRE_GID, 901, "抓包")
        with patch.object(cfg, "data_dir", return_value=folder):
            svc._on_group_datagram(chat, (ALICE, 2425))       # noqa: SLF001
        raw_dir = os.path.join(folder, "unknown_cmd", "raw")
        names = os.listdir(raw_dir)
        self.assertEqual(len(names), 1, f"群通道报文没落盘：{names}")
        self.assertIn("grp", names[0])
        with open(os.path.join(raw_dir, names[0]), "rb") as fh:
            self.assertEqual(fh.read(), chat, "要原样字节，不能只存解析结果")

    def test_service_routes_share_datagrams_before_text_filter(self) -> None:
        svc = self.engine.service
        got: list[tuple] = []
        svc.on_group_share_request = lambda gid, mac, ip: got.append(("req", gid, ip))
        svc.on_group_share_list = lambda gid, mac, ip, text: got.append(
            ("list", gid, ip, text)
        )
        req = gmsg.build_group_share_datagram(
            "n", "h", "AABBCCDDEEFF", WIRE_GID, 223, request=True
        )
        svc._on_group_datagram(req, (BOB, 2425))          # noqa: SLF001
        lst = gmsg.build_group_share_datagram(
            "n", "h", "AABBCCDDEEFF", WIRE_GID, 224, [{"name": "b.txt"}]
        )
        svc._on_group_datagram(lst, (BOB, 2425))          # noqa: SLF001
        self.assertEqual([g[0] for g in got], ["req", "list"])
        self.assertEqual(got[0][1], WIRE_GID)
        self.assertEqual(got[1][2], BOB)

    # ---- 引擎层 ---------------------------------------------------------

    def test_request_group_share_sends_to_peers_and_multicast(self) -> None:
        group = self._group()
        calls: list[tuple] = []
        # ★ 1.8.39：重放 / 内置凭证不属于「三种形态」，别记进 calls。
        def fake(gid, seq, ip="", *, multicast=False, plain=False, tail=b"",
                 replay=b"", replay_kind=""):
            if not replay:
                calls.append((gid, seq, ip, multicast, plain, tail))
            return True

        self.engine.service.send_group_share_request = fake
        self.assertTrue(self.engine.request_group_share(group["id"]))
        # ★ 1.8.32：每份发**三种形态**（加密 / 加密+尾字节 / 明文），所以是 9 条。
        self.assertEqual(len(calls), 9, "两个成员各三份 + 组播三份")
        self.assertEqual(
            [c[3] for c in calls], [False] * 6 + [True] * 3,
            "先两个成员单播，再组播",
        )
        self.assertEqual(
            [(c[4], c[5]) for c in calls[:3]],
            [(False, b""), (False, b"\x00"), (True, b"")],
            "三种形态：加密 / 加密+尾字节（照原版报文）/ 明文",
        )
        self.assertEqual({c[0] for c in calls}, {WIRE_GID})

    def test_settings_announce_my_list_without_touching_global_share(self) -> None:
        group = self._group()
        before = list(getattr(self.settings, "shared_paths", []) or [])
        calls: list[tuple] = []
        self.engine.service.send_group_share_list = (
            lambda gid, seq, entries, ip="", *, multicast=False:
            calls.append((gid, entries, ip, multicast)) or True
        )
        self.assertTrue(self.engine.announce_group_share(group["id"]))
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0][1][0]["name"], "本机.txt")
        self.assertEqual(getattr(self.settings, "shared_paths", []) or [], before,
                         "群共享绝不碰全局文件共享（§2.91）")

    def test_received_list_is_merged_per_group_and_peer(self) -> None:
        group = self._group()
        text = gmsg.build_group_share_text([
            {"name": "远端.txt", "kind": "文件", "size": "3 KB",
             "mtime": "2026-11-06 22:01", "downs": "0", "from": "",
             "path": "C:/远端.txt"}
        ])
        self.engine._on_group_share_list(          # noqa: SLF001
            WIRE_GID, "AABBCCDDEEFF", ALICE, text
        )
        self.assertIn(ALICE, group["remote_share_entries"])
        merged = self.engine.group_share_entries(group["id"])
        self.assertEqual([e["name"] for e in merged], ["本机.txt", "远端.txt"])
        self.assertEqual(merged[1]["ip"], ALICE)
        self.assertTrue(merged[1]["from"], "远端条目要显示『来自于』谁")

    def test_original_binary_list_is_not_faked_as_received(self) -> None:
        group = self._group()
        self.engine._on_group_share_list(          # noqa: SLF001
            WIRE_GID, "AABBCCDDEEFF", ALICE, (b"\x00" * 16).decode("latin1")
        )
        self.assertFalse(group.get("remote_share_entries"),
                         "格式认不出来就不许假装收到了清单")
        # ★ 1.8.25（§2.114）：文案从"待抓包取证"改成"无法识别"—— 原版格式
        #   已经取证到了（UTF-16 + `%d::%s::…`），现在说的是"这段真的不是清单"。
        self.assertTrue(any("无法识别" in s for s in self.logs))

    def test_native_utf16_list_is_parsed(self) -> None:
        """原版格式（UTF-16）的清单必须能解出来（§2.114）。"""
        group = self._group()
        body = "0::原版文件.txt::4096::2026-11-13 23:00:00::haha::2"
        self.engine._on_group_share_list(          # noqa: SLF001
            WIRE_GID, "AABBCCDDEEFF", ALICE, body
        )
        entries = (group.get("remote_share_entries") or {}).get(ALICE) or []
        self.assertEqual([e["name"] for e in entries], ["原版文件.txt"])
        self.assertEqual(entries[0]["size"], "4096 B")
        self.assertEqual(entries[0]["downs"], "2")

    def test_native_v115_is_five_fields_with_hash_sep(self) -> None:
        """§2.115 那条"5 段 ``||`` + ``##``"格式仍要能**解**（老包兼容）。

        ★ 它已经不是现行格式了（2026-11-14 抓包证明真格式是 6 段 ``::`` +
        ``||`` 分条，见 :meth:`test_wire_payload_matches_real_capture`）。
        这里只锁"老包进来别炸"，防止有人顺手删掉兼容分支。
        """
        body = "0||新格式.txt||haha||4096||1794571200##1||子目录||haha||0||0"
        items = gmsg.parse_share_items(body)
        self.assertIsNotNone(items)
        self.assertEqual([i["name"] for i in items], ["新格式.txt", "子目录"])
        self.assertEqual(items[0]["size"], "4096 B")
        self.assertEqual(items[0]["from"], "haha")
        self.assertEqual(items[1]["kind"], "文件夹")
        # 时间在线上是 Unix 秒，展示时转成本地时间串
        self.assertTrue(items[0]["mtime"].startswith("20"))

    def test_share_entries_survive_save_and_load(self) -> None:
        """★★ 1.8.33：``share_entries`` 必须过 ``groups.normalize()`` 的白名单。

        白名单漏一个字段 = **每次加载静默丢一次**（§2.105 的翻版）。实测事故：
        1.8.31 启动一次后 ``settings.json`` 从 3424 字节变 2771 字节，
        ``share_entries`` 整个键消失 ⇒ 我们答 0x9B 变成空清单，原版一刷新
        我们那两行就"没了"。
        """
        from linx.model import groups as groups_mod

        group = self._group()
        group["share_entries"] = [{
            "name": "本机.txt", "kind": "文件", "size": "3 KB",
            "size_bytes": 3072, "mtime": "2026-11-14 21:00:00",
            "downs": "0", "from": "PC", "path": "C:/本机.txt",
        }]
        once = groups_mod.normalize(self.engine.groups())[0]
        twice = groups_mod.normalize([once])[0]
        self.assertEqual(
            [e["name"] for e in twice["share_entries"]], ["本机.txt"],
            "两层 normalize 之后条目还在（落盘一次就没了 = 静默失败）",
        )
        self.assertEqual(twice["share_entries"][0]["size_bytes"], 3072)

    def test_remote_share_entries_survive_save_and_load(self) -> None:
        """★★ 1.8.41（§2.130）：收到原版 0x9B 后，**重启不许把清单弄丢**。

        真机事故：v140 收到 A 的两条群共享并显示了（_ref/v140_group_share.png），
        换到 v141 就「又看不到原版群共享了」。v141 日志 802 行一条 0x9B 都没有，
        但 settings.json 里 ``remote_share_entries`` 也不见了 —— 因为
        ``groups.normalize()`` 的白名单第三次漏了落盘字段，启动时在内存里抹掉、
        随后自动保存把文件也覆盖掉。跟 §2.105 / §2.121 是同一个坑。
        """
        from linx.model import groups as groups_mod

        group = self._group()
        group["remote_share_entries"] = {
            ALICE: [
                {"name": "一份文件.pdf", "kind": "文件", "size": "1.0MB",
                 "size_bytes": 1097106, "mtime": "2026-10-13 22:26:46",
                 "downs": "6", "from": "虚拟w10", "path": "",
                 "seq": 4, "ip": ALICE},
                {"name": "360Downloads", "kind": "目录", "size": "94.2MB",
                 "size_bytes": 98762686, "mtime": "2026-07-11 00:06:02",
                 "downs": "0", "from": "虚拟w10", "path": "",
                 "seq": 5, "ip": ALICE},
                "坏数据",
                {"name": ""},
            ]
        }
        once = groups_mod.normalize(self.engine.groups())[0]
        twice = groups_mod.normalize([once])[0]
        rows = twice["remote_share_entries"].get(ALICE) or []
        self.assertEqual([e["name"] for e in rows],
                         ["一份文件.pdf", "360Downloads"],
                         "两层 normalize 后清单还在，坏条目要被剔掉")
        self.assertEqual(rows[0]["seq"], 4, "序号是「下载」的唯一句柄，不能丢")
        self.assertEqual(rows[0]["downs"], "6", "下载次数不能丢")
        self.assertEqual(rows[0]["from"], "虚拟w10", "来自于不能丢")
        self.assertEqual(rows[1]["kind"], "目录")
        self.assertEqual(groups_mod.normalize([{"id": "a", "name": "x"}])[0]
                         ["remote_share_entries"], {}, "老配置没这个字段 ⇒ 空字典")

    def test_credential_pool_has_four_real_ciphertexts(self) -> None:
        """★★ 1.8.41：4 条凭证都得是抓包原件，且各带一个不同的 seq。

        前 16 字节相同 = CBC 下的固定明文前缀；后 16 字节不同 = seq 在变。
        只内置其中一条、每轮重发 ⇒ 原版按 (MAC, gid, seq) 去重后全吞。
        """
        import os

        names = ("001", "006", "011", "016")
        pool = gmsg.ORIGINAL_SHARE_REQ_CREDENTIALS
        self.assertEqual(len(pool), 4)
        self.assertEqual(gmsg.ORIGINAL_SHARE_REQ_CREDENTIAL, pool[0],
                         "旧名字要继续指向第一条，别把 1.8.39 的脚本弄坏")
        self.assertEqual(len({c[:16] for c in pool}), 1, "固定明文前缀")
        self.assertEqual(len({c[16:] for c in pool}), 4, "四条不同 seq")
        for i, n in enumerate(names):
            path = os.path.join(os.path.dirname(__file__), "..", "_ref",
                                "cap_two_orig",
                                f"{n}_grp154_172.25.0.1.bin")
            if not os.path.exists(path):
                self.skipTest("两个原版的抓包原件不在工作树里")
            with open(path, "rb") as fh:
                self.assertEqual(pool[i], gmsg.group_share_raw_payload(fh.read()),
                                 f"{n} 号凭证必须逐字节等于抓包原件")
        self.assertEqual(gmsg.share_request_credential(5), pool[1], "超界要循环")

    def test_refresh_rotates_the_builtin_credential(self) -> None:
        """每点一次「刷新」换一条凭证，别再永远重发同一个 seq。"""
        seen: list[bytes] = []
        for _ in range(5):
            calls = self._credential_calls()
            cred = [c["replay"] for c in calls
                    if c.get("replay_kind") == "内置凭证"]
            self.assertTrue(cred, "每轮都要发内置凭证")
            self.assertEqual(len(set(cred)), 1, "同一轮内所有目标用同一条")
            seen.append(cred[0])
        pool = gmsg.ORIGINAL_SHARE_REQ_CREDENTIALS
        self.assertEqual(seen, [pool[0], pool[1], pool[2], pool[3], pool[0]])

    def test_share_request_goes_out_plain_and_encrypted(self) -> None:
        """§2.118：``0x9A`` 明文/加密各构一份，哪条原版认就走哪条。

        §2.116 已实证 ``0x9B`` 根本不加密；``0x9A`` 我们过去只发加密版，
        且从来没收到过一条回包 —— 所以"它到底要不要加密"是没定论的。
        两种都发是唯一"两种理论下都安全"的做法。
        """
        plain = gmsg.build_group_share_datagram(
            "我", "测试机", "001122334455", WIRE_GID, 7,
            request=True, encrypt=False,
        )
        enc = gmsg.build_group_share_datagram(
            "我", "测试机", "001122334455", WIRE_GID, 7,
            request=True, encrypt=True,
        )
        # Ver 段第 6 字段 = 密文长度：明文写 0，加密写真实密文长度
        self.assertEqual(plain.split(b"#")[5], b"0")
        self.assertGreater(int(enc.split(b"#")[5]), 0)
        self.assertIn(b"QUNMSGMARK#", plain, "明文版载荷直接可读")
        for data in (plain, enc):
            self.assertEqual(gmsg.group_command_of(data), gmsg.CMD_GROUP_SHARE_REQ)
        # 明文版自己也得解得开（老包兼容 / 自己的回声过滤都靠它）
        msg = gmsg.parse_datagram(plain)
        self.assertIsNotNone(msg)
        self.assertEqual((msg.gid, msg.seq), (WIRE_GID, 7))
        self.assertEqual(msg.kind, "share")

    def test_list_for_unknown_group_is_logged_not_swallowed(self) -> None:
        """gid 对不上本地群时**必须说话** —— 以前静默 return，现象是"收到了却不显示"。"""
        text = gmsg.build_group_share_text([
            {"name": "远端.txt", "kind": "文件", "size": "3 KB",
             "mtime": "2026-11-06 22:01", "downs": "0", "from": "",
             "path": "C:/远端.txt"}
        ])
        self.engine._on_group_share_list(          # noqa: SLF001
            "deadbeef", "AABBCCDDEEFF", ALICE, text
        )
        self.assertTrue(any("没有群" in s for s in self.logs), self.logs)

    def test_received_list_says_so_in_the_log(self) -> None:
        """收到清单要在日志里留一行 —— 打包版没控制台，这是唯一现场证据。"""
        group = self._group()
        text = gmsg.build_group_share_text([
            {"name": "远端.txt", "kind": "文件", "size": "3 KB",
             "mtime": "2026-11-06 22:01", "downs": "0", "from": "",
             "path": "C:/远端.txt"}
        ])
        self.engine._on_group_share_list(          # noqa: SLF001
            WIRE_GID, "AABBCCDDEEFF", ALICE, text
        )
        self.assertTrue(any("1 条清单" in s for s in self.logs), self.logs)

    def test_wire_payload_matches_real_capture(self) -> None:
        """★ 拿**真报文**当金标准（§2.116）。

        这段是 2026-11-14 16:14 两台原版互发时抓到的完整 UDP 报文
        （``_ref/cap2/005_cmd155_172.24.16.1.bin``，177 字节）。谁把格式改回去，
        这条会立刻红。
        """
        raw = bytes.fromhex(
            "315f6c6274365f30233132382337303730464330373446313723302330233023"
            "3430303023393a313739343637313834313a50433a4445534b544f502d52304a"
            "344539543a3135353a63646433363462312a2a303a3a446f776e6c6f6164733a"
            "3a303a3a313037383a3a323032362d31312d31342031343a32393a31383a3a30"
            "7c7c323a3ab1bebbfacdf8c2e72e7478743a3a313a3a39333a3a323031342d30"
            "372d30392031303a32343a30343a3a3000"
        )
        msg = gmsg.parse_datagram(raw)
        self.assertIsNotNone(msg, "原版的明文 0x9B 必须解得开")
        self.assertEqual(msg.command, gmsg.CMD_GROUP_SHARE_ANSWER)
        self.assertEqual(msg.gid, "cdd364b1")
        self.assertEqual(msg.kind, "share")
        items = gmsg.parse_share_items(msg.text)
        self.assertIsNotNone(items)
        self.assertEqual([i["name"] for i in items], ["Downloads", "本机网络.txt"])
        # 类型字段：0 = 目录、1 = 文件（实证，不是反过来）
        self.assertEqual(items[0]["kind"], "文件夹")
        self.assertEqual(items[1]["kind"], "文件")
        self.assertEqual(items[1]["size"], "93 B")
        self.assertEqual(items[1]["mtime"], "2014-07-09 10:24:04")

    def test_wire_payload_is_plaintext_gbk(self) -> None:
        """我们自己组出来的应答，骨架必须和原版那条**逐段同形**（§2.116）。"""
        raw = gmsg.build_share_answer_native("cdd364b1", [
            {"name": "Downloads", "kind": "目录", "size": "1078",
             "mtime": "2026-11-14 14:29:18", "downs": "0"},
            {"name": "本机网络.txt", "kind": "文件", "size": "93",
             "mtime": "2014-07-09 10:24:04", "downs": "0"},
        ])
        text = raw.decode("gbk")
        self.assertTrue(text.startswith("cdd364b1**"))
        self.assertTrue(text.endswith("\x00"))
        self.assertEqual(
            text.rstrip("\x00"),
            "cdd364b1**0::Downloads::0::1078::2026-11-14 14:29:18::0"
            "||1::本机网络.txt::1::93::2014-07-09 10:24:04::0",
        )
        # 整条不加密：Ver 段第 6 字段（密文长度）必须是 0
        dgram = gmsg.build_group_share_datagram(
            "PC", "DESKTOP-R0J4E9T", "7070FC074F17", "cdd364b1", 1,
            [{"name": "x.txt", "kind": "文件", "size": "1",
              "mtime": "2026-11-14 14:29:18"}],
            answer=True,
        )
        head = dgram.split(b":", 5)
        self.assertEqual(head[0].split(b"#")[5], b"0", "Ver 段密文长度必须是 0")
        self.assertTrue(dgram.endswith(b"\x00"))

    def test_answer_uses_primary_mac_and_plain_wire_format(self) -> None:
        """★ §2.116：应答必须 (a) 明文、(b) 封套 MAC = 真网卡、(c) 网线格式。

        三组对照实验（同一份载荷，只换封套 MAC，原版窗口看反应）：

        ==============  ==========================  ==============
        封套 MAC        在原版眼里                  结果
        ==============  ==========================  ==============
        ``AA0B0C0D0E0F``  谁也不是                    列表纹丝不动
        ``00155D011101``  虚机原版（真成员）          两行都显示
        ``7070FC074F17``  本机真网卡（自己）          两行都显示
        ==============  ==========================  ==============

        ⇒ 原版收到 0x9B 先按封套 MAC 去成员表找人，查不到整条丢。
        所以不能用 ``group_identity_mac()``（首字节置了本地管理位，成员表里
        没有这个人），必须用 ``primary_mac()``。
        """
        got: list[bytes] = []
        self.engine.service._send_group_share = (      # noqa: SLF001
            lambda data, ip, mc, label="": got.append(data) or True
        )
        ok = self.engine.service.send_group_share_list(
            WIRE_GID, 1,
            [{"name": "泥秋共享目录", "kind": "目录", "size": "0",
              "mtime": "2026-11-14 16:20:00", "downs": "0"}],
            "10.0.0.9", multicast=False,
        )
        self.assertTrue(ok)
        data = got[0]
        fields = data.split(b"#", 7)
        self.assertEqual(fields[2], primary_mac().encode(), "封套 MAC 必须是真网卡")
        self.assertEqual(fields[5], b"0", "密文长度 0 ⇒ 明文")
        payload = data.split(b":", 5)[5]
        self.assertTrue(payload.startswith(WIRE_GID.encode() + b"**"))
        self.assertTrue(payload.endswith(b"\x00"))
        msg = gmsg.parse_datagram(data)
        self.assertEqual(msg.gid, WIRE_GID)
        self.assertEqual(msg.kind, "share")

    def test_group_share_sends_leave_a_wire_log(self) -> None:
        """★ 1.8.30：群共享每条都要留网线日志。

        事故背景：用户按我说的去翻 ``linx.log`` 想确认"0x9A 到底发没有"，
        日志里只有 ``0x94`` 那几行 —— 因为群通道**一条都没写**。
        "发了什么 / 发给谁 / 明文还是加密 / 成功没有"必须能对上账。
        """
        svc = self.engine.service
        svc.transport.send_multicast = lambda *a, **k: 1
        svc._send_to = lambda ip, data: True       # noqa: SLF001
        entry = {"name": "远端.txt", "kind": "文件", "size": "3 KB",
                 "mtime": "2026-11-14 16:20:00", "downs": "0"}
        with self.assertLogs("linx.service", level="INFO") as cap:
            svc.send_group_share_request(
                WIRE_GID, 11, "10.0.0.9", multicast=False, plain=False
            )
            svc.send_group_share_request(
                WIRE_GID, 12, "10.0.0.9", multicast=False, plain=True
            )
            svc.send_group_share_list(WIRE_GID, 13, [entry], multicast=True)
        text = "\n".join(cap.output)
        self.assertIn("0x9A 加密", text)
        self.assertIn("0x9A 明文", text, "明文那条要能一眼看出来")
        self.assertIn("0x9B", text)
        self.assertIn("组播×1", text)
        self.assertIn("10.0.0.9", text, "发给谁也要写")

    def test_refresh_opens_a_quiet_window_for_group_traffic(self) -> None:
        """★ 1.8.32：点「刷新」后 8 秒内收到的**任何**群报文都要留一行。

        用户甩来 1.8.31 的日志：4 条 0x9A + 1 条 0x94 全发出去了，然后一片空白。
        可 `0xCC`（群水位）本来就是静默处理的 —— "原版没答" 和 "原版答了但没有
        一行记录"分不开。这个窗口只覆盖刷新后的几秒，心跳不会刷屏。
        """
        svc = self.engine.service
        svc.transport.send_multicast = lambda *a, **k: 1
        svc._send_to = lambda ip, data: True       # noqa: SLF001
        with self.assertLogs("linx.service", level="INFO") as cap:
            svc.send_group_share_request(WIRE_GID, 21, "10.0.0.9", multicast=False)
        self.assertTrue(any("0x9A" in line for line in cap.output))

        # 窗口内来一条 0xCC（原版"我没有清单可报"就是回这个，以前**一声不吭**）
        data = gmsg.build_datagram(
            "haha", "VM", "00155D011101", WIRE_GID, 21, "", command=0xCC,
        )
        with self.assertLogs("linx.service", level="INFO") as cap2:
            svc._on_group_datagram(data, ("172.24.28.89", 2425))   # noqa: SLF001
        self.assertTrue(
            any("等待期" in line and "0xCC" in line for line in cap2.output),
            cap2.output,
        )

    def test_own_plain_answer_is_not_shown_twice(self) -> None:
        """★ §2.116：自己发出去的 0x9B 被回环收回来时**不能再当别人的清单**。

        应答的封套 MAC 现在是 ``primary_mac()``，原来那条"key == 群身份串就丢"
        盖不住它；不过滤的话「群共享文件」窗会把自己的共享再列一遍（翻倍）。
        """
        svc = self.engine.service
        got: list[tuple] = []
        svc.on_group_share_list = lambda *a: got.append(a)
        payload = gmsg.build_share_answer_native(WIRE_GID, [
            {"name": "自己的.txt", "kind": "文件", "size": "1",
             "mtime": "2026-11-14 14:29:18"},
        ])
        mine = gmsg.build_datagram(
            "PC", "HOST", primary_mac(), WIRE_GID, 1, "",
            command=gmsg.CMD_GROUP_SHARE_ANSWER, font_mark="",
            plain_override=payload, encrypt=False,
        )
        svc._on_group_datagram(mine, (ALICE, 2425))          # noqa: SLF001
        self.assertEqual(got, [], "自己的回声必须丢掉")

        other = gmsg.build_datagram(
            "PC", "HOST", "AABBCCDDEEFF", WIRE_GID, 2, "",
            command=gmsg.CMD_GROUP_SHARE_ANSWER, font_mark="",
            plain_override=payload, encrypt=False,
        )
        svc._on_group_datagram(other, (ALICE, 2425))         # noqa: SLF001
        self.assertEqual(len(got), 1, "别人的清单要照样收")

    # ---- 1.8.35：回声重放 —— 绕开"0x9A 密钥拿不到"（§2.123）----

    @staticmethod
    def _peer_9a(mac: str, payload: bytes, packet_no: int = 128) -> bytes:
        """造一条**别人的** 0x9A：封套声明 32、实发 33 字节（照原版原样）。"""
        head = (f"1_lbt6_0#{packet_no}#{mac}#0#0#32#4000#"
                f"9:{packet_no}:haha:VM:154:").encode()
        return head + payload

    def test_stash_remembers_peer_share_request_payload(self) -> None:
        """收到的 0x9A 解不开也要**把载荷记下来** —— 稍后原样重放。

        §2.115 说过原版 0x9A 用的是 ``this+0xf8`` 那个 16 字节字段、只取前 15
        个字符，不是 MAC。既然猜不到，就别猜：把它自己的密文塞回去。
        """
        svc = self.engine.service
        payload = bytes(range(33))
        raw = self._peer_9a("00155D011101", payload)
        svc._on_group_datagram(raw, ("172.24.28.89", 2425))   # noqa: SLF001
        self.assertEqual(svc.last_share_request_payload("172.24.28.89"), payload)
        # 没收到过的人要回空
        self.assertEqual(svc.last_share_request_payload(ALICE), b"")

    def test_own_9a_echo_is_not_stashed(self) -> None:
        """组播会把自己的 0x9A 原样收回来，别把**自己**的载荷当成对端的。"""
        svc = self.engine.service
        mine = self._peer_9a(primary_mac(), bytes(range(33)))
        svc._on_group_datagram(mine, (ALICE, 2425))           # noqa: SLF001
        self.assertEqual(svc.last_share_request_payload(ALICE), b"")

    # ---- 1.8.37：群报文号必须和原版同量级（§2.125）----

    def test_group_packet_no_is_unix_seconds_like_originals(self) -> None:
        """★★ 真因：群报文号曾用 ``random.randrange(1, 1<<30)``（1972 年量级）。

        2026-11-15 抓到两个原版之间的 0x9A/0x9B 原件
        （``_ref/cap_two_orig/001_grp154_172.25.0.1.bin``，107 字节）。
        逐字段比对：封套 7 段、昵称、主机、命令号、载荷长度、总长**全一样**，
        只有报文号差一个时代 —— 原版 ``1794770267``，我们 ``81977141``。
        原版把我们的 0x9A 当旧报文静默丢，连 0xCC 都不回；
        0x9B 是明文不带这个约束，所以「原版看我们」一直是通的。
        """
        import os
        import time

        path = os.path.join(os.path.dirname(__file__), "..", "_ref", "cap_two_orig",
                            "001_grp154_172.25.0.1.bin")
        if not os.path.exists(path):
            self.skipTest("两个原版的抓包原件不在工作树里")
        with open(path, "rb") as fh:
            orig = fh.read()

        mine = gmsg.build_group_share_datagram(
            "PC", "DESKTOP-R0J4E9T", "7070FC074F17", WIRE_GID, 31862655,
            request=True, encrypt=True,
        ) + b"\x00"                       # 原版是「声明 32 / 实发 33」
        op = orig.split(b"#", 7)
        mp = mine.split(b"#", 7)
        self.assertEqual(mp[:7], op[:7], "封套 7 段必须逐段相等")
        ot = op[7].split(b":", 5)
        mt = mp[7].split(b":", 5)
        self.assertEqual(mt[2:5], ot[2:5], "昵称/主机/命令号")
        self.assertEqual(len(mt[5]), len(ot[5]), "载荷长度（33）")
        self.assertEqual(len(mine), len(orig), "总长（107）")
        # ★ 1.8.41：容差从 60 秒放宽到一天。``next_packet_no()`` 是**进程内
        #   全局单调计数器**（同一秒内连发要 +1），和别的模块连跑时会被前面
        #   几百个用例一路推高（实测 330 个用例漂移 410），单跑却必过 ——
        #   这是顺序依赖的偶发失败，不是报文号落回随机数。真正判据是下面
        #   那条 ``> 1_700_000_000``（1972 年量级的随机值约 3 千万）。
        self.assertLess(abs(int(mt[1]) - int(time.time())), 86400,
                        "报文号必须是 Unix 秒量级，不能再落回随机小数")
        self.assertGreater(int(mt[1]), 1_700_000_000)

    def test_group_packet_no_keeps_increasing_within_one_second(self) -> None:
        """同一秒内连发多条群报文也不能撞号（共用了带锁的全局计数器）。"""
        nums = [gmsg.build_datagram("PC", "HOST", "7070FC074F17",
                                    WIRE_GID, i, "").split(b"#", 7)[7]
                .split(b":", 5)[1] for i in range(5)]
        vals = [int(n) for n in nums]
        self.assertEqual(vals, sorted(vals))
        self.assertEqual(len(set(vals)), len(vals), "报文号不许重复")

    def test_immediate_replay_works_on_the_real_captured_0x9a(self) -> None:
        """拿 2026-11-14 从虚机原版抓到的 109 字节原件跑一遍（§2.124）。

        单测里那段构造的假载荷再像也不算数；这条走的是真报文。
        """
        import os

        path = os.path.join(os.path.dirname(__file__), "..", "_ref", "g9a2",
                            "001_0x9A_172.24.28.89.bin")
        if not os.path.exists(path):
            self.skipTest("真机原件不在工作树里")
        with open(path, "rb") as fh:
            raw = fh.read()
        payload = gmsg.group_share_raw_payload(raw)
        self.assertEqual(len(raw), 109)
        self.assertEqual(len(payload), 33)

        svc = self.engine.service
        sent: list[bytes] = []
        svc._send_to = lambda ip, data: (sent.append(data), True)[1]      # noqa: SLF001
        svc._on_group_datagram(raw, ("172.24.28.89", 2425))             # noqa: SLF001
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].endswith(payload), "真原件的载荷要一字不改")
        parts = sent[0].split(b"#", 7)
        self.assertEqual(parts[5], b"32", "声明 32 / 实发 33，照原版口径")
        self.assertEqual(parts[7].split(b":", 5)[4], b"154", "命令号 0x9A")
        self.assertEqual(len(gmsg.group_share_raw_payload(sent[0])), 33)

    def test_replay_fires_the_moment_peer_asks(self) -> None:
        """★ 1.8.36（§2.124）：不等用户点「刷新」—— 收到 0x9A 当场回重放。

        v136 真机：原版 23:18:35 发 0x9A，用户 23:19:33 才刷新，隔了 58 秒，
        原版群共享窗早就不活动了。这一条把重放挪回它**正在问清单**的那一刻。
        """
        svc = self.engine.service
        sent: list[tuple[str, bytes]] = []
        svc._send_to = lambda ip, data: (sent.append((ip, data)), True)[1]  # noqa: SLF001
        payload = bytes(range(33))
        svc._on_group_datagram(                                  # noqa: SLF001
            self._peer_9a("00155D011101", payload), ("172.24.28.89", 2425)
        )
        self.assertEqual(len(sent), 1, "只发一条，不刷屏")
        ip, data = sent[0]
        self.assertEqual(ip, "172.24.28.89")
        self.assertTrue(data.endswith(payload), "载荷必须是原版那段原文")
        self.assertEqual(data.split(b"#", 7)[5], b"32", "声明仍写 32")

    def test_immediate_replay_is_throttled(self) -> None:
        """原版连发 0x9A 时一秒内只回一次，别把链路刷满。"""
        svc = self.engine.service
        sent: list[bytes] = []
        svc._send_to = lambda ip, data: (sent.append(data), True)[1]      # noqa: SLF001
        payload = bytes(range(33))
        for n in range(4):
            svc._on_group_datagram(                              # noqa: SLF001
                self._peer_9a("00155D011101", payload, packet_no=128 + n),
                ("172.24.28.89", 2425),
            )
        self.assertEqual(len(sent), 1)

    def test_own_echo_never_triggers_a_replay(self) -> None:
        """自己组播出去的 0x9A 收回来时不能触发重放（否则自激循环）。"""
        svc = self.engine.service
        sent: list[bytes] = []
        svc._send_to = lambda ip, data: (sent.append(data), True)[1]      # noqa: SLF001
        svc._on_group_datagram(                                  # noqa: SLF001
            self._peer_9a(primary_mac(), bytes(range(33))), (ALICE, 2425)
        )
        self.assertEqual(sent, [])

    def test_replay_datagram_copies_payload_verbatim(self) -> None:
        """重放包 = 我们自己的头 + **对端那段原始密文**，声明仍写 32。"""
        payload = bytes(range(33))
        data = gmsg.build_share_request_replay(
            "PC", "HOST", "7070FC074F17", payload,
        )
        self.assertTrue(data.endswith(payload), "载荷必须一字节不改")
        parts = data.split(b"#", 7)
        self.assertEqual(len(parts), 8)
        self.assertEqual(parts[2], b"7070FC074F17", "封套 MAC 用我们的真网卡")
        self.assertEqual(parts[5], b"32", "声明 32、实发 33，照原版口径")
        self.assertEqual(parts[7].split(b":", 5)[4], b"154", "命令号 0x9A")
        self.assertEqual(len(parts[7].split(b":", 5)[5]), 33)

    def test_engine_replays_before_other_variants(self) -> None:
        """「刷新」时**先发重放**，且只借**别的原版**的载荷（§2.126）。

        1.8.38 真机对照实验：把目标机自己那条 0x9A 塞回去 ⇒ 0/5 回包；
        借第三方的 ⇒ 5/5 被受理。所以载荷的 key 不能是目标 IP。
        """
        svc = self.engine.service
        payload = bytes(range(33))
        third = "192.168.1.99"                            # 另一台原版
        svc._share_req_payload[third] = payload           # noqa: SLF001
        calls: list[dict] = []

        def fake(wire, seq, ip="", **kw):
            calls.append({"ip": ip, **kw})
            return True

        svc.send_group_share_request = fake
        svc.transport.send_multicast = lambda *a, **k: 1
        self.engine.request_group_share(self._group()["id"])
        self.assertTrue(calls, "一条都没发")
        self.assertEqual(calls[0]["ip"], ALICE)
        self.assertEqual(calls[0].get("replay"), payload, "第一条必须是重放")

    # ---- 1.8.38：过期成员 IP / 0x94 那条腿 / 只借第三方载荷 ----

    def test_foreign_payload_never_comes_from_the_target_itself(self) -> None:
        """真机实验：自己的 0x9A 回声发回给自己，原版一条都不回。"""
        svc = self.engine.service
        payload = bytes(range(33))
        svc._share_req_payload[ALICE] = payload           # noqa: SLF001
        self.assertEqual(svc.foreign_share_request_payload(ALICE), b"")
        self.assertEqual(svc.foreign_share_request_payload(BOB), payload)
        svc._share_req_payload["192.168.1.99"] = bytes([7]) * 33  # noqa: SLF001
        self.assertEqual(svc.foreign_share_request_payload(ALICE),
                         bytes([7]) * 33, "第三方载荷可以借")

    def test_recent_group_peer_replaces_stale_member_ip(self) -> None:
        """虚机换了 IP 后，刷新不能还往旧地址打（v138 日志的实景）。"""
        import time

        svc = self.engine.service
        group = self._group()
        group["members"] = ["172.24.28.89"]             # 已失效的旧地址
        svc._group_active_ips["172.25.2.50"] = time.monotonic()  # noqa: SLF001
        svc._local_ips = {"127.0.0.1", "192.168.1.21"}   # noqa: SLF001
        peers = self.engine._group_share_peers(group)     # noqa: SLF001
        self.assertIn("172.24.28.89", peers, "静态配置仍保留，万一对端还在")
        self.assertIn("172.25.2.50", peers, "必须补上当前在线的原版")
        svc._local_ips.add("172.25.2.50")                 # noqa: SLF001
        self.assertNotIn("172.25.2.50",
                         self.engine._group_share_peers(group),  # noqa: SLF001
                         "本机自己的组播回声不能当成对端")

    def test_stale_members_do_not_skip_the_public_share_leg(self) -> None:
        """旧写法 ``peers or online`` 会短路 ⇒ 0x94 一条没发（asked=0）。"""
        svc = self.engine.service
        group = self._group()
        group["members"] = ["172.24.28.89"]             # 在线表里没有它
        asked: list[str] = []
        svc.send_orig_share_request = (
            lambda peer, **kw: asked.append(peer.ip)
        )
        svc.send_group_share_request = lambda *a, **k: True
        svc.transport.send_multicast = lambda *a, **k: 1
        self.engine.request_group_share(group["id"])
        self.assertIn(ALICE, asked, "必须退回到在线表")
        self.assertIn(BOB, asked)
        self.assertNotIn("172.24.28.89", asked, "不在线就不该问")

    # ---- 1.8.39：内置原版 0x9A 凭证的「最后一试」（§2.127）--------------

    def test_builtin_credential_matches_the_real_capture(self) -> None:
        """内置常量必须**逐字节**等于抓包原件里的那段 33 字节密文。

        取自 ``_ref/cap_two_orig/001_grp154_172.25.0.1.bin``（本机原版 B
        发的 107 字节 0x9A）。手抄错一个字节，真机实验就白做了。
        """
        import os

        path = os.path.join(os.path.dirname(__file__), "..", "_ref", "cap_two_orig",
                            "001_grp154_172.25.0.1.bin")
        if not os.path.exists(path):
            self.skipTest("两个原版的抓包原件不在工作树里")
        with open(path, "rb") as fh:
            orig = fh.read()
        payload = gmsg.group_share_raw_payload(orig)
        self.assertEqual(len(payload), 33)
        self.assertEqual(gmsg.ORIGINAL_SHARE_REQ_CREDENTIAL, payload)
        self.assertEqual(orig.split(b"#", 7)[5], b"32",
                         "封套声明 32、实发 33，照原版口径")

    def _credential_calls(self, group: dict | None = None) -> list[dict]:
        """跑一次「刷新」，把 ``send_group_share_request`` 的调用记下来。"""
        svc = self.engine.service
        calls: list[dict] = []

        def fake(wire, seq, ip="", **kw):
            calls.append({"ip": ip, **kw})
            return True

        svc.send_group_share_request = fake
        svc.transport.send_multicast = lambda *a, **k: 1
        self.engine.request_group_share((group or self._group())["id"])
        return calls

    def test_refresh_sends_builtin_credential_before_the_guess_variants(self) -> None:
        """「刷新」必须用 **service 自己的发送链路** 把内置凭证单播出去。

        ★ 这是 1.8.39 与之前所有临时端口探针的唯一区别：探针从
          ``bind((iface, 0))`` 发，只拿到 ``0xCC``；这一版走程序绑定的
          2425，把「源端口 / 身份上下文」这个变量补上。绝不能组播
          （组播会收到自己的回声，日志里制造假线索）。
        """
        calls = self._credential_calls()
        cred = [c for c in calls if c.get("replay_kind") == "内置凭证"]
        self.assertTrue(cred, "一条内置凭证都没发")
        self.assertTrue(all(c["replay"] == gmsg.ORIGINAL_SHARE_REQ_CREDENTIAL
                            for c in cred), "凭证一字节都不能改")
        self.assertTrue(all(c["multicast"] is False for c in cred))
        self.assertEqual({c["ip"] for c in cred}, {ALICE, BOB},
                         "当前在线的群成员都要问到")
        first_guess = next(i for i, c in enumerate(calls) if not c.get("replay"))
        self.assertLess(max(i for i, c in enumerate(calls)
                            if c.get("replay_kind") == "内置凭证"),
                        first_guess, "凭证要排在三种猜密钥形态之前")

    def test_builtin_credential_needs_no_captured_foreign_payload(self) -> None:
        """真机上常常一台别的原版都没有 ⇒ 回声重放为空，凭证仍要发。

        v139 日志里 ``回声重放 1 份`` 借的还是目标机 A 自己那条（按 §2.126
        本来就不该发）。内置凭证就是为了摆脱这个前提。
        """
        self.engine.service._share_req_payload.clear()   # noqa: SLF001
        calls = self._credential_calls()
        cred = [c for c in calls if c.get("replay_kind") == "内置凭证"]
        self.assertEqual(len(cred), 2, "ALICE / BOB 各一份")
        self.assertFalse(any(c.get("replay") and not c.get("replay_kind")
                             for c in calls), "没有第三方载荷就不该有回声重放")

    def test_builtin_credential_falls_back_to_online_table(self) -> None:
        """成员表里全是过期 IP 时，凭证仍要打到当前在线的原版。"""
        group = self._group()
        group["members"] = ["172.24.28.89"]             # 虚机换过 IP
        calls = self._credential_calls(group)
        targets = {c["ip"] for c in calls if c.get("replay_kind") == "内置凭证"}
        self.assertIn(ALICE, targets)
        self.assertIn(BOB, targets)

    def test_replay_kind_only_changes_the_wire_log(self) -> None:
        """``replay_kind`` 只改日志文案，**报文必须逐字节不变**。"""
        from unittest.mock import patch

        svc = self.engine.service
        got: list[tuple[bytes, str]] = []
        svc._send_group_share = (                      # noqa: SLF001
            lambda data, ip, mc, label="": got.append((data, label)) or True
        )
        cred = gmsg.ORIGINAL_SHARE_REQ_CREDENTIAL
        with patch.object(gmsg, "_next_packet_no", return_value=1794770267):
            svc.send_group_share_request(
                WIRE_GID, 31, "10.0.0.9", multicast=False, replay=cred,
            )
            svc.send_group_share_request(
                WIRE_GID, 32, "10.0.0.9", multicast=False, replay=cred,
                replay_kind="内置凭证",
            )
        self.assertEqual(len(got), 2)
        self.assertEqual(got[0][0], got[1][0], "形状相同，别把凭证另外组一遍包")
        self.assertIn("回声重放", got[0][1])
        self.assertIn("内置凭证", got[1][1],
                      "linx.log 里必须能分开判读这两种来源")
        self.assertTrue(got[1][0].endswith(cred))

    def test_download_request_matches_real_capture(self) -> None:
        """★ §2.117：原版点「下载」发的是 ``0x9C``，载荷 ``<gid>**<序号>_<时:分>``。

        这段是 2026-11-14 16:37:40 在虚机原版里双击「本机网络.txt」时抓到的
        完整 UDP 报文（``_ref/cap_dl/003_grp156_172.24.28.89.bin``，93 字节）。
        **载荷里没有文件名** —— 只有序号和修改时间的时:分。
        """
        raw = bytes.fromhex(
            "315f6c6274365f302331323823303031353544303131313031233023"
            "302330233430303023393a313739343631333735363a686168613a44"
            "45534b544f502d534737415048563a3135363a63646433363462312a"
            "2a325f31303a323400"
        )
        msg = gmsg.parse_datagram(raw)
        self.assertIsNotNone(msg)
        self.assertEqual(msg.command, gmsg.CMD_GROUP_SHARE_DOWNLOAD)
        self.assertEqual(msg.gid, "cdd364b1")
        self.assertEqual(msg.text, "2_10:24")
        self.assertEqual(gmsg.parse_download_key(msg.text), (2, "10:24"))

        # 我们自己组出来的载荷必须和原版**逐字节相同**
        mine = gmsg.build_download_request("cdd364b1", 2, "2014-07-09 10:24:04")
        self.assertEqual(mine, raw.split(b":", 5)[5])

    def test_engine_resolves_download_key_to_local_entry(self) -> None:
        """收到 0x9C 要能按「序号」回查到本地那一条（否则无从发送）。"""
        # 引擎会真实检查文件是否存在；用临时真文件，别写死 Windows 路径，
        # 否则 Linux CI 上整条都被当成"缓存失效"过滤掉。
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        local_path = os.path.join(tmp_dir.name, "本机网络.txt")
        with open(local_path, "w", encoding="utf-8") as fh:
            fh.write("x" * 93)

        group = self._group()
        group["share_entries"] = [
            {"name": "第一个.txt", "kind": "文件", "size": "1",
             "mtime": "2026-11-14 10:24:00", "downs": "0", "from": "我",
             "path": "C:/tmp/第一个.txt"},
            {"name": "第二个.txt", "kind": "文件", "size": "2",
             "mtime": "2026-11-14 10:25:00", "downs": "0", "from": "我",
             "path": "C:/tmp/第二个.txt"},
            {"name": "本机网络.txt", "kind": "文件", "size": "93",
             "mtime": "2014-07-09 10:24:04", "downs": "0", "from": "我",
             "path": local_path},
        ]
        self.settings.chat_groups = [group]
        self.logs.clear()
        raw = gmsg.build_group_share_download_datagram(
            "haha", "DESKTOP-SG7APHV", "AABBCCDDEEFF", WIRE_GID, 1,
            2, "2014-07-09 10:24:04",
        )
        # ★ 1.8.27：定位之后必须**真的发出去**（§2.117 实测：共享方回的就是
        #   标准点对点文件邀约 SENDMSG|FILEATTACHOPT，复用现有发送通路）
        calls: list[tuple] = []
        self.engine.send_files = (
            lambda ip, paths, text="": (
                calls.append((ip, tuple(paths))), ([], [])
            )[1]
        )
        self.engine.service._on_group_datagram(raw, (ALICE, 2425))  # noqa: SLF001
        self.assertTrue(
            any("本机网络.txt" in s for s in self.logs),
            f"应该按序号 2 定位到第三条，实际日志：{self.logs}",
        )
        self.assertEqual(
            calls, [(ALICE, (local_path,))],
            "定位到条目后必须把**那一条的路径**交给 send_files",
        )

    def test_missing_local_file_is_reported_not_sent(self) -> None:
        """清单是缓存：磁盘上被删/改名时不能假装发得出去。"""
        group = self._group()
        group["share_entries"] = [
            {"name": "早没了.txt", "kind": "文件", "size": "1",
             "mtime": "2026-11-14 10:24:00", "downs": "0", "from": "我",
             "path": "C:/tmp/这个文件不存在-9f3a.txt"},
        ]
        self.settings.chat_groups = [group]
        self.logs.clear()
        calls: list[tuple] = []
        self.engine.send_files = (
            lambda ip, paths, text="": (calls.append(ip), ([], []))[1]
        )
        raw = gmsg.build_group_share_download_datagram(
            "haha", "DESKTOP-SG7APHV", "AABBCCDDEEFF", WIRE_GID, 1,
            0, "2026-11-14 10:24:00",
        )
        self.engine.service._on_group_datagram(raw, (ALICE, 2425))  # noqa: SLF001
        self.assertEqual(calls, [], "文件不在磁盘上就不该发")
        self.assertTrue(
            any("找不到" in s for s in self.logs),
            f"必须明说找不到，实际日志：{self.logs}",
        )

    def test_native_roundtrip_keeps_both_separators_safe(self) -> None:
        """名字里的 ``|`` ``#`` ``:`` 会被洗掉，否则整条会错位。"""
        raw = gmsg.build_share_answer_native(WIRE_GID, [
            {"name": "a|b#c:d.txt", "kind": "文件", "size": "1024",
             "mtime": "2026-11-13 20:00:00", "from": "泥秋"},
        ])
        text = raw.decode("gbk")
        self.assertTrue(text.startswith(WIRE_GID + "**"))
        gid, items = gmsg.parse_share_native(raw)
        self.assertEqual(gid, WIRE_GID)
        self.assertEqual(items[0]["name"], "a_b_c_d.txt")
        self.assertEqual(items[0]["size"], "1024 B")
        self.assertEqual(items[0]["mtime"], "2026-11-13 20:00:00")
        # 条目里没有"共享者"字段了：原版是从报文头的昵称取「来自于」的
        self.assertEqual(items[0].get("from", ""), "")

    def test_request_from_a_peer_gets_an_answer(self) -> None:
        group = self._group()
        calls: list[tuple] = []
        self.engine.service.send_group_share_list = (
            lambda gid, seq, entries, ip="", *, multicast=False:
            calls.append((gid, entries, ip)) or True
        )
        self.engine._on_group_share_request(       # noqa: SLF001
            WIRE_GID, "AABBCCDDEEFF", ALICE
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][2], ALICE, "只回给提问的人，不刷屏")
        self.assertEqual(calls[0][1][0]["name"], "本机.txt")

    # ---- 界面层 ---------------------------------------------------------

    def test_dialog_lists_local_and_remote_entries(self) -> None:
        from linx.ui.group_panels import GroupShareDialog

        group = self._group()
        group["remote_share_entries"] = {
            ALICE: [{"name": "原版共享.zip", "kind": "文件", "size": "9 KB",
                     "mtime": "2026-11-06 22:02", "downs": "0",
                     "from": "haha", "ip": ALICE, "path": "C:/原版共享.zip"}]
        }
        dlg = GroupShareDialog(None, group, app=self.app)
        self.addCleanup(dlg.deleteLater)
        self.assertEqual(dlg.table.rowCount(), 2)
        self.assertEqual(dlg.table.item(1, 0).text(), "原版共享.zip")

    # ---- 1.8.34：空表不许闷着 —— 把"为什么读不到"写在表下面（§2.122）----

    def test_empty_window_explains_why_instead_of_staying_silent(self) -> None:
        """一条别人的条目都没有时显示说明行；有一条就不显示。

        用户连着三次甩日志问"为什么原版共享我这里看不到"，窗口却空着不说话。
        结论是协议层不可达（``0x9A`` 的密钥只在原版进程里），那就得写在界面上。
        """
        from linx.ui.group_panels import GroupShareDialog

        dlg = GroupShareDialog(None, self._group(), app=self.app)
        self.addCleanup(dlg.deleteLater)
        self.assertFalse(dlg.hint.isHidden(), "空表必须给一句话，不许闷着")
        self.assertIn("原版", dlg.hint.text())

        # 版面三条：不压表格、不压按钮、**不切字**
        self.assertGreaterEqual(dlg.hint.y(), dlg.table.y() + dlg.table.height())
        self.assertLessEqual(dlg.hint.y() + dlg.hint.height(), dlg.setting_btn.y())
        need = dlg.hint.fontMetrics().horizontalAdvance(dlg.hint.text())
        self.assertLessEqual(need, dlg.hint.width(),
                             f"说明行会切字：需要 {need}px，只有 {dlg.hint.width()}px")

    def test_hint_disappears_once_a_remote_entry_shows_up(self) -> None:
        from linx.ui.group_panels import GroupShareDialog

        group = self._group()
        group["remote_share_entries"] = {
            ALICE: [{"name": "原版共享.zip", "kind": "文件", "size": "9 KB",
                     "mtime": "2026-11-06 22:02", "downs": "0",
                     "from": "haha", "ip": ALICE, "path": "C:/原版共享.zip"}]
        }
        dlg = GroupShareDialog(None, group, app=self.app)
        self.addCleanup(dlg.deleteLater)
        self.assertTrue(dlg.hint.isHidden(), "有内容就别废话")

    # ---- 1.8.28：六列口径照原版「群共享文件」窗（§2.117 逐字读出来的）----

    def test_group_size_text_matches_original_samples(self) -> None:
        """原版「大小」列四个真实样本：``1KB`` / ``2KB`` / ``1.0MB`` / ``5.1MB``。

        取证：跨进程读原版 listview 拿到 —— ``本机网络.txt`` 实际 **93 字节**
        显示 ``1KB``；``Downloads`` 递归 **1078 字节** 显示 ``2KB``；
        那份 pdf **1096082 字节** 显示 ``1.0MB``；目录 ``5.1MB``。
        """
        from linx.ui.group_panels import group_size_text

        self.assertEqual(group_size_text(93), "1KB")
        self.assertEqual(group_size_text(1078), "2KB")
        self.assertEqual(group_size_text(1096082), "1.0MB")
        self.assertEqual(group_size_text(5347737), "5.1MB")
        # KB 是**向上取整**：1025 字节也得是 2KB，不是 1KB
        self.assertEqual(group_size_text(1025), "2KB")
        # **没有空格** —— 局域网那个共享窗才是 "262.5 MB"（带空格），别互抄
        self.assertNotIn(" ", group_size_text(275331439))

    def test_local_directory_row_uses_original_collar(self) -> None:
        """目录行：类型=目录、大小=2KB、时间带秒，**只有下载次数留空**。"""
        from linx.ui.group_panels import GroupShareDialog, group_share_entries

        group = self._group()
        folder = os.path.join(self.tmp.name, "群目录")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "a.bin"), "wb") as fh:
            fh.write(b"x" * 1078)
        group["share_paths"] = [folder]
        group["share_entries"] = group_share_entries([folder], "我")
        dlg = GroupShareDialog(None, group, app=self.app)
        self.addCleanup(dlg.deleteLater)

        self.assertEqual(dlg.table.item(0, 1).text(), "目录", "原版写「目录」不写「文件夹」")
        self.assertEqual(dlg.table.item(0, 2).text(), "2KB")
        self.assertRegex(
            dlg.table.item(0, 3).text(),
            r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$",
            "原版「修改时间」带秒",
        )
        self.assertEqual(dlg.table.item(0, 4).text(), "", "原版目录行没有「下载次数」")
        # ★ 1.8.40 推翻旧断言：原版窗口截图 `_ref/vm_share_now.png` 里
        #   `360Downloads`（目录）那行的「来自于」照样是
        #   `虚拟w10(DESKTOP-SG7APHV)172.25.2.50`。§2.117 那次 listview
        #   把后两列读成空，是 32/64 位 LVITEMW 结构体的坑，不是原版没写。
        self.assertTrue(dlg.table.item(0, 5).text(),
                        "目录行的「来自于」不能是空白")

    def test_file_row_keeps_down_count_and_sender(self) -> None:
        from linx.ui.group_panels import GroupShareDialog, group_share_entries

        group = self._group()
        path = os.path.join(self.tmp.name, "本机网络.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("x" * 93)
        group["share_entries"] = group_share_entries([path], "我")
        group["remote_share_entries"] = {}
        dlg = GroupShareDialog(None, group, app=self.app)
        self.addCleanup(dlg.deleteLater)

        self.assertEqual(dlg.table.item(0, 1).text(), "文件")
        self.assertEqual(dlg.table.item(0, 2).text(), "1KB", "93 字节按原版口径是 1KB")
        self.assertEqual(dlg.table.item(0, 4).text(), "0", "文件行的下载次数要显示 0")
        self.assertTrue(dlg.table.item(0, 5).text(), "文件行的「来自于」不能空")

    # ---- 1.8.40：下载次数 / 目录行来自于 / 不弹模态框（§2.129）--------

    def test_group_row_keeps_dir_downs_and_sender_for_the_wire(self) -> None:
        """显示层留空不许污染数据层：0x9B 里目录条目的 downs 要照发。"""
        from linx.ui.group_panels import group_row

        row = group_row({
            "name": "共享目录", "kind": "目录", "size": "2KB",
            "mtime": "2026-11-15 21:00:00", "downs": "7",
            "from": "PC(DESKTOP-R0J4E9T)172.25.0.1(PC)",
        })
        self.assertEqual(row["downs"], "7")
        self.assertTrue(row["from"])
        body = gmsg.build_share_answer_native(WIRE_GID, [row]).decode("gbk")
        self.assertTrue(body.rstrip("\x00").endswith("::7"),
                        "目录条目的下载次数必须进 0x9B 清单")

    def test_group_share_download_bumps_downs_and_persists(self) -> None:
        """原版下载我们的群共享文件 ⇒ 次数 +1，并通知 app 落盘。"""
        import os

        group = self._group()
        path = os.path.join(self.tmp.name, "被下载.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("x")
        group["share_entries"] = [{
            "name": "被下载.txt", "kind": "文件", "size": "1KB",
            "mtime": "2026-11-15 21:00:00", "downs": "0",
            "from": "我", "path": path,
        }]
        group["remote_share_entries"] = {}
        self.engine._groups = [group]                  # noqa: SLF001
        self.settings.chat_groups = self.engine._groups
        sent: list[tuple] = []
        self.engine.send_files = (
            lambda ip, paths, text="": sent.append((ip, list(paths))) or True
        )
        self.engine._on_group_share_download(          # noqa: SLF001
            WIRE_GID, "0_21:00", ALICE)
        self.assertEqual(group["share_entries"][0]["downs"], "1")
        self.assertEqual(len(sent), 1)
        self.assertTrue(self.changes, "必须发 groups_changed 让 app 落盘")
        self.engine._on_group_share_download(          # noqa: SLF001
            WIRE_GID, "0_21:00", ALICE)
        self.assertEqual(group["share_entries"][0]["downs"], "2", "每次下载都加")

    def test_download_success_never_opens_a_modal_box(self) -> None:
        """用户原话「界面都卡住了」：成功时绝不弹 QMessageBox。"""
        from unittest.mock import patch
        from PySide6.QtCore import Qt
        from linx.ui.group_panels import GroupShareDialog

        group = self._group()
        group["remote_share_entries"] = {
            ALICE: [{"name": "远端.txt", "kind": "文件", "size": "1 KB",
                     "mtime": "2026-11-15 21:00:00", "downs": "0",
                     "from": "haha", "ip": ALICE, "path": "C:/远端.txt",
                     "seq": 4}]
        }

        class _Dlg(GroupShareDialog):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self.closed = 0

            def close(self):
                self.closed += 1
                return super().close()

        dlg = _Dlg(None, group, app=self.app)
        self.addCleanup(dlg.deleteLater)
        dlg.table.item(1, 0).setCheckState(Qt.Checked)
        self.engine.request_group_share_download = lambda gid, item: True
        with patch("linx.ui.group_panels.QMessageBox.information") as box:
            dlg._download()                            # noqa: SLF001
        box.assert_not_called()
        self.assertEqual(dlg.closed, 1, "按原版行为发完直接关窗")

    def test_download_without_selection_shows_inline_error(self) -> None:
        """没勾选 ⇒ 表格下方红字，不弹窗。"""
        from unittest.mock import patch
        from linx.ui.group_panels import GroupShareDialog

        dlg = GroupShareDialog(None, self._group(), app=self.app)
        self.addCleanup(dlg.deleteLater)
        with patch("linx.ui.group_panels.QMessageBox.information") as box:
            dlg._download()                            # noqa: SLF001
        box.assert_not_called()
        self.assertFalse(dlg.hint.isHidden(), "提示行要露出来")
        self.assertIn("先勾选", dlg.hint.text())
        self.assertIn("c62828", dlg.hint.styleSheet(), "失败用红字")

    def test_directory_row_blank_downs_is_display_only(self) -> None:
        """界面目录行下载次数留空，但数据条目里计数还在。"""
        import os
        from linx.ui.group_panels import GroupShareDialog, group_share_entries

        folder = os.path.join(self.tmp.name, "共享目录")
        os.makedirs(folder, exist_ok=True)
        group = self._group()
        entries = group_share_entries([folder], "我")
        entries[0]["downs"] = "3"                     # 已被下载过 3 次
        group["share_entries"] = entries
        group["remote_share_entries"] = {}
        dlg = GroupShareDialog(None, group, app=self.app)
        self.addCleanup(dlg.deleteLater)
        self.assertEqual(dlg.table.item(0, 4).text(), "", "照原版：界面留空")
        self.assertEqual(entries[0]["downs"], "3", "数据不许被显示层抹掉")
        self.assertTrue(dlg.table.item(0, 5).text(), "来自于照常显示")

    def test_remote_short_time_is_padded_to_seconds(self) -> None:
        """远端清单只给到分时，补成原版那样带秒，别让同一列两种长度。"""
        from linx.ui.group_panels import group_row

        row = group_row({"name": "a.txt", "kind": "文件", "size": "9 KB",
                         "mtime": "2026-11-06 22:02", "downs": "3", "from": "haha"})
        self.assertEqual(row["mtime"], "2026-11-06 22:02:00")
        self.assertEqual(row["downs"], "3")

    def test_wire_size_prefers_exact_bytes(self) -> None:
        """发 0x9B 要用**精确字节数**，不能用 ``5.1MB`` 这种显示串反推。"""
        from linx.protocol import group_message as gm

        body = gm.build_share_answer_native(
            "cdd364b1",
            [{"name": "课件", "kind": "目录", "size": "5.1MB", "size_bytes": 5347737,
              "mtime": "2026-07-11 00:06:49", "downs": "0"}],
        )
        text = body.decode("gbk").strip("\x00")
        self.assertIn("::5347737::", text, f"应带上精确字节数，实际：{text!r}")

    # ---- 1.8.28：下载认「行首复选框」，走真正的 0x9C ----

    def test_wire_parse_keeps_item_seq(self) -> None:
        """``0x9B`` 每条前面的**序号**必须留着 —— 0x9C 的载荷里只有它。"""
        from linx.protocol import group_message as gm

        items = gm.parse_share_items("2::本机网络.txt::1::93::2014-07-09 10:24:04::0")
        self.assertIsNotNone(items)
        self.assertEqual(items[0]["seq"], 2)
        self.assertEqual(items[0]["size_bytes"], 93)

    def test_engine_sends_09c_for_entry_with_seq(self) -> None:
        group = self._group()
        sent: list[tuple] = []
        self.engine.service.send_group_share_download = (
            lambda gid, seq, ip, item_seq, mtime: sent.append(
                (gid, ip, item_seq, mtime)) or True
        )
        ok = self.engine.request_group_share_download(
            group["id"],
            {"name": "课件.pdf", "ip": ALICE, "seq": 2,
             "mtime": "2026-10-13 22:26:46"},
        )
        self.assertTrue(ok)
        self.assertEqual(sent, [(WIRE_GID, ALICE, 2, "2026-10-13 22:26:46")],
                         "0x9C 只带 序号 + 时:分，不带文件名")

    def test_engine_refuses_entry_without_seq(self) -> None:
        """``0x95`` 文件共享来的条目没有序号 ⇒ 别硬发 0x9C，让界面退回按名字要。"""
        group = self._group()
        self.engine.service.send_group_share_download = (
            lambda *a, **k: self.fail("没有序号就不该发 0x9C")
        )
        self.assertFalse(self.engine.request_group_share_download(
            group["id"], {"name": "a.pdf", "ip": ALICE}))

    def _dialog_with_remote(self):
        from linx.ui.group_panels import GroupShareDialog

        group = self._group()
        group["share_entries"] = []
        group["remote_share_entries"] = {
            ALICE: [{"name": "课件.pdf", "kind": "文件", "size": "1.0MB",
                     "size_bytes": 1096082, "mtime": "2026-10-13 22:26:46",
                     "downs": "6", "from": "haha", "seq": 2, "ip": ALICE}]
        }
        dlg = GroupShareDialog(None, group, app=self.app)
        self.addCleanup(dlg.deleteLater)
        return dlg, group

    def test_download_reads_checkboxes_not_selection(self) -> None:
        """用户原话："要选中群共享文件前面的复选框再点下载"。

        选高亮行**不算** —— 原版 ``LVS_EX_CHECKBOXES``，只认复选框状态。
        """
        from unittest.mock import patch

        from PySide6.QtCore import Qt

        dlg, group = self._dialog_with_remote()
        calls: list[tuple] = []
        self.engine.request_group_share_download = (
            lambda gid, entry: calls.append((gid, entry.get("name"))) or True
        )

        dlg.table.selectRow(0)                     # 只是高亮
        with patch("linx.ui.group_panels.QMessageBox.information"):
            dlg._download()
        self.assertEqual(calls, [], "只选中不勾选时不许发请求")

        dlg.table.item(0, 0).setCheckState(Qt.Checked)
        self.assertEqual(dlg.checked_rows(), [0])
        with patch("linx.ui.group_panels.QMessageBox.information"):
            dlg._download()
        self.assertEqual(calls, [(group["id"], "课件.pdf")])

    def test_check_all_and_none_toggle_checkboxes(self) -> None:
        dlg, _group = self._dialog_with_remote()
        dlg.all_btn.click()
        self.assertEqual(dlg.checked_rows(), [0])
        dlg.none_btn.click()
        self.assertEqual(dlg.checked_rows(), [])

    # ---- 1.8.29：明文群报文的分流、节流、群消息 MAC ----

    def test_plain_9c_is_recognised_as_group_datagram(self) -> None:
        """原版点下载发来的**明文** ``0x9C`` 必须被认成群报文。

        这条十六进制是 2026-11-14 原版真实发来的原件（日志里那条
        ``暂未处理的命令 UNKNOWN_0x9C``）。它的 Ver 段第 6 字段（密文长度）
        是 ``0``，和普通报文一模一样 —— 只按长度分流就一定掉进单播分支。
        """
        from linx.protocol import group_message as gmsg

        raw = bytes.fromhex(
            "315f6c6274365f302331323823303031353544303131313031233023302330"
            "233430303023393a313739343631333939313a686168613a4445534b544f502d"
            "534737415048563a3135363a38373232373165352a2a305f32323a333200"
        )
        tail = raw.split(b"#", 7)[7]
        self.assertTrue(gmsg.looks_like_group_payload(tail), "明文 0x9C 必须认出来")
        msg = gmsg.parse_datagram(raw)
        self.assertEqual(msg.gid, "872271e5")
        self.assertEqual(msg.text, "0_22:32", "载荷就是「序号_时:分」，没有文件名")

    def test_normal_ipmsg_payload_is_not_group(self) -> None:
        """普通 IPMSG 报文不能被误判成群报文（否则握手全断）。"""
        from linx.protocol import group_message as gmsg

        tail = b"9:1234567:PC:DESKTOP-R0J4E9T:32:\xe4\xbd\xa0\xe5\xa5\xbd"
        self.assertFalse(gmsg.looks_like_group_payload(tail))

    def test_share_ping_throttle_is_short(self) -> None:
        """盲答节流必须**远小于**两次刷新之间的间隔。

        ★ 曾经是 5 秒：原版刷新会先清空表格再等应答，5 秒内第二次刷新我们
          一声不吭 ⇒ 原版那边空白。用户报的"刷新几下就看不见"就是这个。
        """
        import time as _time

        ALICE_IP = "172.24.28.89"
        self.assertTrue(self.engine.service._share_ping_allowed(ALICE_IP))
        self.assertFalse(
            self.engine.service._share_ping_allowed(ALICE_IP), "同一次刷新的重复投递要挡"
        )
        _time.sleep(0.4)
        self.assertTrue(
            self.engine.service._share_ping_allowed(ALICE_IP), "下一次刷新必须照答"
        )

    def test_group_text_uses_real_nic_mac(self) -> None:
        """群消息封套 MAC 用真网卡 —— 原版点发送者名字开单聊要靠它对上号。"""
        from linx.net.transport import primary_mac

        # 基类 setUp 已经把 send_group_datagram 整个换成记录器了（根本不上网），
        # 那条路看不到真实封套。这里把它摘掉，让类上的真方法跑一遍，
        # 再把最后的 send_multicast 换成记录器 —— 只截网络出口，不截构包。
        del self.engine.service.send_group_datagram
        sent: list[bytes] = []
        self.engine.service.transport.send_multicast = (
            lambda data, addr, port=None: sent.append(data) or 1
        )
        self.engine.service.send_group_datagram("872271e5", 1234, "hi")
        self.assertTrue(sent, "群消息要真发出去")
        mac = sent[0].split(b"#", 3)[2].decode("ascii")
        self.assertEqual(mac, primary_mac(), "封套 MAC 必须是真网卡")

    def test_share_from_text_matches_original_four_parts(self) -> None:
        """「来自于」= ``显示名(主机名)IP(昵称)``，两个原版样本逐字比对。"""
        self.assertEqual(
            self.engine._share_from_text("PC", "DESKTOP-R0J4E9T", "172.24.16.1", "PC"),
            "PC(DESKTOP-R0J4E9T)172.24.16.1(PC)",
        )
        self.assertEqual(
            self.engine._share_from_text(
                "haha", "DESKTOP-SG7APHV", "172.24.28.89", "haha"
            ),
            "haha(DESKTOP-SG7APHV)172.24.28.89(haha)",
        )

    def test_refresh_button_really_asks_the_group(self) -> None:
        from linx.ui.group_panels import GroupShareDialog

        group = self._group()
        asked: list[str] = []
        self.engine.request_group_share = lambda gid: asked.append(gid) or True
        dlg = GroupShareDialog(None, group, app=self.app)
        self.addCleanup(dlg.deleteLater)
        dlg.refresh_btn.click()
        self.assertEqual(asked, [group["id"]])

    # ---- 与原版已定案的 0x94/0x95 共享通道对接 -------------------------

    def test_group_share_paths_never_leak_into_file_share(self) -> None:
        """★ 1.8.43（§2.134）：群共享路径**绝不许**出现在文件共享通道。

        用户实测：「在 ttt 群里设置的群共享文件，原版查看文件共享时也出现了，
        原版应该只能在 ttt 群共享里看到」。1.8.42 曾把 ``share_paths`` 并进
        ``published_share_items()``，想借 ``0x96`` 让原版进群目录 —— 方向错了：
        原版群共享窗进目录走 **``0x98``**（``unknown_cmd/0x0098_01.bin``
        = ``2::22:20::\\soft``），文件共享通道只该服务 ``settings.share_items``。
        """
        group = self._group()
        path = os.path.join(self.tmp.name, "群共享.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("x")
        group["share_paths"] = [path]
        self.settings.share_enabled = False
        self.assertNotIn(path, self.engine.published_share_items(),
                         "0x94/0x95 只答文件共享，群路径必须留在群通道里")
        self.assertNotIn(path, self.engine.share_items())
        self.assertNotIn(os.path.basename(path),
                         [e["name"] for e in self.engine.published_share_entries()])
        self.assertIsNone(
            self.engine.share_path(os.path.basename(path)),
            "文件共享的路径闸也不许认群共享路径",
        )
        self.assertIn(path, self.engine.group_share_items(),
                      "群共享通道自己还得看得见这些路径")
        self.assertNotIn(path, list(self.settings.share_items or []),
                         "只读合并，绝不写回全局共享配置（§2.91）")

    def test_group_share_paths_survive_a_reload(self) -> None:
        """★ 1.8.17（§2.105）：``normalize()`` 必须保住 ``share_paths``。

        真机事故：``groups.normalize()`` 的白名单里没有 ``share_paths`` ⇒
        每次启动加载群表时这个字段就被丢掉（只在内存丢，肉眼看不出来），
        而且**下次落盘就把丢失写进文件**，一次重启后群共享目录永久消失。

        后果链：``engine.group_share_items()``（群共享通道那一侧）读不到路径 ⇒
        原版在群共享窗里问清单时我们回**空清单** ⇒ 用户看到"复刻版共享了目录，
        原版群共享里也看不到"。

        所以这条测试必须**走 normalize 这条真实的加载路径**，不能只看
        ``group["share_paths"]`` 赋值完还在不在。
        """
        group = self._group()
        path = os.path.join(self.tmp.name, "群共享目录")
        os.makedirs(path, exist_ok=True)
        group["share_paths"] = [path]

        reloaded = groups_mod.normalize(self.settings.chat_groups)
        same = next(g for g in reloaded if g["id"] == group["id"])
        self.assertEqual(same.get("share_paths"), [path],
                         "重新加载后群共享目录丢了")

        # 再往下走一步：换成"加载后的群表"，群共享通道必须看得见它，
        # 而文件共享通道（0x94/0x95）一条都不能带出去（1.8.43 §2.134）
        self.engine._groups = reloaded          # noqa: SLF001
        self.assertIn(path, self.engine.group_share_items())
        self.assertNotIn(
            os.path.basename(path),
            [e["name"] for e in self.engine.published_share_entries()],
            "群共享目录绝不许混进 0x94/0x95 那份文件共享清单（1.8.43 §2.134）",
        )

    # ---- 1.8.42：非模态 / 视图对标 / 双击进目录（§2.131） ----------------

    def test_group_share_window_is_modeless_and_reused(self) -> None:
        """开着「群共享文件」窗要能回群聊窗说话 —— 不许 ``exec()``。"""
        from linx.ui.group_chat import GroupChatWindow
        from linx.ui.group_panels import GroupShareDialog

        group = self._group()
        self.engine.request_group_share = lambda gid: True
        win = GroupChatWindow(self.app)
        self.addCleanup(win.deleteLater)
        win.select_group(group["id"])
        with patch.object(
            GroupShareDialog, "exec",
            side_effect=AssertionError("群共享窗不该走模态 exec()"),
        ):
            win.open_group_share()
            first = win._group_share_dialog
            self.assertIsNotNone(first)
            self.assertFalse(first.isModal(), "isModal() 必须为 False")
            win.open_group_share()
            self.assertIs(win._group_share_dialog, first, "重复打开要复用同一实例")
        self.addCleanup(first.deleteLater)

    def test_group_share_view_matches_original_pixels(self) -> None:
        """列宽/单行不换行/行高/小图标：按 2026-11-16 原版截图逐项对齐。"""
        from linx.ui.group_panels import GroupShareDialog

        group = self._group()
        dlg = GroupShareDialog(None, group, app=self.app)
        self.addCleanup(dlg.deleteLater)
        self.assertGreater(sum(dlg.WIDTHS), 666,
                           "列总宽要超出表格，原版才有底部那对 < > 滚动箭头")
        self.assertFalse(dlg.table.wordWrap(), "原版单元格单行截断，不折行")
        self.assertEqual(dlg.table.verticalHeader().defaultSectionSize(), 20)
        head = dlg.table.item(0, 0)
        self.assertFalse(head.icon().isNull(), "名称列要有文件/文件夹小图标")
        self.assertEqual(head.checkState(), Qt.Unchecked, "复选框仍在")

    def test_double_click_enters_group_share_dir_and_goes_up(self) -> None:
        """双击目录进去看明细，第一行 ``..`` 退回上层，``..`` 不许被下载。"""
        from linx.ui.group_panels import GroupShareDialog

        group = self._group()
        self.engine.group_share_entries = lambda gid: [{
            "name": "共享目录", "kind": "目录", "size": "1KB", "size_bytes": 1024,
            "mtime": "2026-11-16 21:00:00", "downs": "0", "from": "我",
            "path": os.path.join(self.tmp.name, "共享目录"),
        }]
        self.engine.share_children = lambda rel: [
            {"name": "子文件.txt", "size": 1, "mtime": 0, "dir": False, "index": 0},
        ]
        dlg = GroupShareDialog(None, group, app=self.app)
        self.addCleanup(dlg.deleteLater)
        self.assertEqual(dlg.table.rowCount(), 1)
        dlg.table.itemDoubleClicked.emit(dlg.table.item(0, 0))
        self.assertEqual(dlg.table.item(0, 0).text(), "..", "进去后第一行是 ..")
        self.assertEqual(dlg.table.rowCount(), 2)
        dlg.check_all(True)
        self.assertNotIn(0, dlg.checked_rows(), "「全选」也不能把 .. 当文件下载")
        dlg.table.itemDoubleClicked.emit(dlg.table.item(0, 0))
        self.assertEqual(dlg.table.item(0, 0).text(), "共享目录", "双击 .. 回到根层")

    def test_subdir_multi_download_uses_093_not_group_channel(self) -> None:
        """子目录里勾多个条目下载 ⇒ 原版 ``0x93`` 点名，不是群通道 ``0x9C``。"""
        from linx.ui.group_panels import GroupShareDialog

        group = self._group()
        self.engine.group_share_entries = lambda gid: [{
            "name": "远端目录", "kind": "目录", "size": "1KB", "size_bytes": 1024,
            "mtime": "2026-11-16 21:00:00", "downs": "0", "from": "虚拟w10",
            "ip": ALICE, "index": 0, "source": "linx",
        }]
        self.engine.clear_share_list = lambda ip: None
        self.engine.request_share_open_dir = lambda *a, **k: True
        self.engine.share_list_of = lambda ip: [
            {"name": "子文件.txt", "size": 1, "mtime": 0, "dir": False, "index": 0},
            {"name": "子目录", "size": 0, "mtime": 0, "dir": True, "index": 1},
        ]
        calls: list[tuple] = []
        self.engine.request_share_download = (
            lambda ip, index, hhmm="", name="": calls.append(("0x93", ip, index, name)) or True
        )
        self.engine.request_group_share_download = (
            lambda *a, **k: calls.append(("0x9C",)) or True
        )
        dlg = GroupShareDialog(None, group, app=self.app)
        self.addCleanup(dlg.deleteLater)
        dlg.table.itemDoubleClicked.emit(dlg.table.item(0, 0))
        dlg.check_all(True)
        dlg.down_btn.click()
        self.assertEqual([c[0] for c in calls], ["0x93", "0x93"],
                         "两项都要按 0x95 的序号点名；0x9C 只认根层清单")
        self.assertEqual([c[2] for c in calls], [0, 1])

    def test_share_open_dir_normalizes_numeric_group_path(self) -> None:
        """原版群共享窗可能把 0x9B 的持久序号（或 gid 前缀）当路径发过来。"""
        self.engine._served_lists[ALICE] = [      # noqa: SLF001
            {"name": "共享目录"}, {"name": "另一个.txt"},
        ]
        self.assertEqual(
            self.engine._normalize_open_dir_path(ALICE, "872271e5\\0"),
            "共享目录",
        )
        self.assertEqual(
            self.engine._normalize_open_dir_path(ALICE, "共享目录\\sub"),
            "共享目录\\sub", "普通路径不许被改写",
        )

    def test_personal_share_list_is_bridged_but_labelled(self) -> None:
        """★ 1.8.16：对方的**个人**文件共享会并进群共享窗，但必须标来源。

        历史：1.8.11 直接把这条桥接删了，理由是用户被一份「haha 单独共享的
        PDF」误导过（那不是群共享）。但撤销的前提是"群共享有自己的通道"，
        而 §2.104 已经证明那条通道（``0x9A``/``0x9B``）的密钥是原版本机一个
        不透明字段 ⇒ **永远解不开**，撤销桥接的结果是群共享窗永远空白。

        所以改成"并进来 + 诚实标注"：条目仍在，但「来自于」列必须写明
        ``（文件共享）``，用户一眼能分辨它的出处。
        """
        from linx.ui.group_panels import GroupShareDialog

        group = self._group()
        self.engine._share_lists[ALICE] = [     # noqa: SLF001
            {"name": "原版共享.zip", "size": 2048,
             "mtime": "2026-11-06 22:02", "source": "linx"}
        ]
        merged = self.engine.group_share_entries(group["id"])
        hit = [e for e in merged if e["name"] == "原版共享.zip"]
        self.assertEqual(len(hit), 1, "文件共享条目要并进群共享窗（否则永远空白）")
        self.assertTrue(
            str(hit[0].get("from") or "").endswith("（文件共享）"),
            f"必须标清出处，实际 from={hit[0].get('from')!r}",
        )
        self.assertEqual(hit[0].get("ip"), ALICE)

        dlg = GroupShareDialog(None, group, app=self.app)
        self.addCleanup(dlg.deleteLater)
        row = next(
            r for r in range(dlg.table.rowCount())
            if dlg.table.item(r, 0) is not None
            and dlg.table.item(r, 0).text() == "原版共享.zip"
        )
        self.assertIn("（文件共享）", dlg.table.item(row, 5).text(),
                      "「来自于」列要带出处后缀")

    def test_group_channel_entry_wins_over_file_share_duplicate(self) -> None:
        """群通道报过同名条目时，文件共享那份不许再出现（(ip, 文件名) 去重）。"""
        group = self._group()
        group["remote_share_entries"] = {
            ALICE: [{"name": "同名.zip", "kind": "文件", "from": "haha",
                     "ip": ALICE}]
        }
        self.engine._share_lists[ALICE] = [     # noqa: SLF001
            {"name": "同名.zip", "size": 1, "source": "linx"}
        ]
        rows = [e for e in self.engine.group_share_entries(group["id"])
                if e["name"] == "同名.zip"]
        self.assertEqual(len(rows), 1, "同一条不许出现两遍")
        self.assertEqual(rows[0].get("from"), "haha", "群通道那份优先")

    def test_refresh_asks_both_group_and_file_share(self) -> None:
        """★ 1.8.16：刷新要发 0x9A（群通道）**和** 0x94（文件共享）。

        1.8.11 只发 0x9A。§2.104 证明 0x9A 对原版是死路（密钥解不开）⇒
        只发它等于什么都没做，用户点「刷新」永远看不到东西。
        """
        group = self._group()
        asked: list[str] = []
        group_asks: list[tuple] = []
        def fake_group(gid, seq, ip="", *, multicast=False, plain=False,
                       tail=b"", replay=b"", replay_kind=""):
            if not replay:              # 1.8.39：只统计三种形态
                group_asks.append((ip, multicast, plain))
            return True

        self.engine.service.send_group_share_request = fake_group
        self.engine.service.send_orig_share_request = (
            lambda peer, *, public=True, extra="":
            asked.append(peer.ip)
        )
        self.assertTrue(self.engine.request_group_share(group["id"]))
        self.assertEqual(sorted(asked), sorted([ALICE, BOB]),
                         "每个成员都要问一次 0x94")
        self.assertEqual(
            [c[:2] for c in group_asks],
            [(ALICE, False)] * 3 + [(BOB, False)] * 3 + [("", True)] * 3,
            "两个成员各三份单播 + 三份组播（三种形态）",
        )

    def test_download_of_remote_entry_really_requests_the_file(self) -> None:
        from unittest.mock import patch
        from linx.ui.group_panels import GroupShareDialog

        group = self._group()
        group["remote_share_entries"] = {
            ALICE: [{"name": "原版共享.zip", "kind": "文件", "size": "9 KB",
                     "mtime": "", "downs": "0", "from": "haha",
                     "ip": ALICE, "path": "C:/原版共享.zip"}]
        }
        dlg = GroupShareDialog(None, group, app=self.app)
        self.addCleanup(dlg.deleteLater)
        # ★ 1.8.28：改成**勾复选框**（用户纠正的姿势）。这条条目没有序号
        #   （不是群通道报来的）⇒ 退回按名字要，走 request_share_file。
        from PySide6.QtCore import Qt

        dlg.table.item(1, 0).setCheckState(Qt.Checked)
        with patch.object(self.engine, "request_share_file") as req, patch(
            "PySide6.QtWidgets.QMessageBox.information"
        ):
            dlg._download()                                   # noqa: SLF001
        req.assert_called_once_with(ALICE, "原版共享.zip")


class TestGroupUI189(_EngineCase):
    """1.8.9：群内组织默认收起 / 群聊窗跟皮肤 / 格式条按钮不是摆设。"""

    def setUp(self) -> None:
        super().setUp()
        _qapp()
        self.app = _FakeApp(self.engine, self.settings)
        self.online(ALICE, BOB)

    def _group(self) -> dict:
        group = self.make_group(members=(ALICE, BOB))
        self.settings.chat_groups = [group]
        return group

    def _window(self, group: dict):
        from linx.ui.group_chat import GroupChatWindow

        win = GroupChatWindow(self.app, group["id"])
        self.addCleanup(win.deleteLater)
        return win

    # ---- 群视图：默认收起，单击群名才展开 ------------------------------

    def test_group_organization_is_collapsed_until_clicked(self) -> None:
        """用户原话：「组织不是默认就展开的，单击群名字才展开」。"""
        from PySide6.QtWidgets import QListWidget, QListWidgetItem

        from linx.ui.main_window import MainWindow

        class _View:
            """只借用 MainWindow 的三个方法，不构造整个主窗（无网络/托盘）。"""

            _expanded_group_ids = MainWindow._expanded_group_ids
            _insert_group_children = MainWindow._insert_group_children
            _on_group_item_clicked = MainWindow._on_group_item_clicked

            def __init__(self, app, widget):
                self.app = app
                self.group_list = widget

        group = self._group()
        lst = QListWidget()
        self.addCleanup(lst.deleteLater)
        view = _View(self.app, lst)

        item = QListWidgetItem(group["name"])
        item.setData(Qt.UserRole, group["id"])
        lst.addItem(item)
        self.assertEqual(lst.count(), 1, "默认只显示群名，不铺「群内组织」")

        view._on_group_item_clicked(item)                     # noqa: SLF001
        self.assertGreater(lst.count(), 1, "单击群名要展开")
        self.assertTrue(lst.item(1).text().endswith("群内组织"))
        self.assertTrue(lst.item(2).text().strip().startswith("│")
                        or lst.item(2).text().strip().startswith("└"),
                        "第二行起是成员行")

        view._on_group_item_clicked(item)                     # noqa: SLF001
        self.assertEqual(lst.count(), 1, "再单击要收起")

    def test_clicking_a_member_row_does_not_toggle(self) -> None:
        from PySide6.QtWidgets import QListWidget, QListWidgetItem

        from linx.ui.main_window import MainWindow

        class _View:
            _expanded_group_ids = MainWindow._expanded_group_ids
            _insert_group_children = MainWindow._insert_group_children
            _on_group_item_clicked = MainWindow._on_group_item_clicked

            def __init__(self, app, widget):
                self.app = app
                self.group_list = widget

        group = self._group()
        lst = QListWidget()
        self.addCleanup(lst.deleteLater)
        view = _View(self.app, lst)
        member = QListWidgetItem("    │   └─ 张三")
        member.setData(Qt.UserRole, group["id"])
        member.setData(Qt.UserRole + 1, ALICE)
        lst.addItem(member)
        view._on_group_item_clicked(member)                   # noqa: SLF001
        self.assertEqual(lst.count(), 1, "成员行单击不展开、不重刷")

    # ---- 群聊窗配色跟皮肤 ---------------------------------------------

    def test_group_chat_window_follows_skin_palette(self) -> None:
        """用户：「页面配色怎么又和飞秋原版风格一致了？要和皮肤风格一致」。"""
        group = self._group()
        win = self._window(group)
        pal = win.palette
        self.assertIn(pal.list_bg, win.message_view.styleSheet(),
                      "消息区要用皮肤聊天底色")
        self.assertIn(pal.border, win.member_list.styleSheet(),
                      "成员列表边框要用皮肤边框色")
        # 1.8.7 那套照抄原版的淡青硬编码必须彻底清掉
        for css in (
            win.message_view.styleSheet(),
            win.member_list.styleSheet(),
            win.input_edit.styleSheet(),
        ):
            for stale in ("#8fdfcc", "#d9f4eb", "#cbe9dd", "#f4fbf8", "#e6f7ef"):
                self.assertNotIn(stale, css)

    # ---- 格式条：7 颗功能 + 回车锁都要有真功能 -------------------------

    def test_format_bar_buttons_are_not_decorative(self) -> None:
        group = self._group()
        win = self._window(group)
        self.assertEqual(len(win.format_buttons), 8)
        for btn in win.format_buttons:
            self.assertTrue(btn.toolTip().strip(),
                            "每颗按钮都要说清自己干什么，不能是摆设")

        # 复制全部：真的写进剪贴板
        win.message_view.setPlainText("群消息一行")
        win._copy_all()                                       # noqa: SLF001
        self.assertEqual(QApplication.clipboard().text(), "群消息一行")

        # 最右那颗锁：真的改配置（和单聊窗同一个开关）
        before = bool(getattr(self.settings, "send_with_enter", False))
        win._toggle_send_with_enter()                         # noqa: SLF001
        self.assertNotEqual(
            bool(getattr(self.settings, "send_with_enter", False)), before
        )
        self.assertIn("回车发送", win.format_lock.toolTip())

    def test_enter_only_sends_when_lock_is_on(self) -> None:
        """默认 Enter 只换行（§2.75）；开了锁才发送。"""
        from PySide6.QtCore import QEvent, Qt
        from PySide6.QtGui import QKeyEvent

        group = self._group()
        win = self._window(group)
        sent: list[str] = []
        win.send_current = lambda: sent.append("send")        # type: ignore[assignment]

        def _press(key):
            ev = QKeyEvent(QEvent.KeyPress, key, Qt.NoModifier)
            return win.eventFilter(win.input_edit, ev)

        self.assertFalse(_press(Qt.Key_Return), "默认不拦 Enter（它要换行）")
        self.assertEqual(sent, [])

        self.settings.send_with_enter = True
        self.assertTrue(_press(Qt.Key_Return), "开锁后 Enter 走发送口")
        self.assertEqual(sent, ["send"])


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestGroupNodeMenu1818(unittest.TestCase):
    """★ 1.8.18（§2.106）：主窗口**右键群名**的菜单要和原版截图逐字一致。

    用户给的截图（原版 3.0.0.1）：
    ``发群组消息 / 给群组成员发送文件 / 修改群组资料 / 成员管理 /
    群消息设置▸ / ── / 退出该群``。
    1.8.17 及以前主窗口群视图右键**不分点在哪**，一律弹"新建群/搜索群/
    导出/导入"那 4 项 —— 群名上根本没有群级操作，更没有"退出该群"。
    """

    def setUp(self) -> None:
        self.app = _qapp()

    def test_entries_match_original_screenshot(self) -> None:
        from linx.ui.group_chat import (
            GROUP_MSG_OPTIONS,
            GROUP_NODE_MENU_ENTRIES,
            build_group_node_menu,
        )

        calls: list[str] = []
        menu = build_group_node_menu(
            None,
            {"name": "tt11", "msg_options": {"block_all": True}},
            on_chat=lambda: calls.append("chat"),
            on_files=lambda: calls.append("files"),
            on_profile=lambda: calls.append("profile"),
            on_members=lambda: calls.append("members"),
            on_option=lambda k, c: calls.append(f"option:{k}:{c}"),
            on_leave=lambda: calls.append("leave"),
        )
        self.addCleanup(menu.deleteLater)

        got = [None if a.isSeparator() else a.text() for a in menu.actions()]
        # ★ 1.9.79：GROUP_NODE_MENU_ENTRIES 现在是惰性翻译表（TrTable），
        #   直接比对象会永不相等 —— 先展开成 tuple 再比。
        self.assertEqual(tuple(got), tuple(GROUP_NODE_MENU_ENTRIES),
                         "项名/顺序/分隔线要和原版截图一致")

        sub = next(a for a in menu.actions() if a.text() == "群消息设置").menu()
        self.assertIsNotNone(sub, "「群消息设置」必须是带箭头的一级菜单")
        self.assertEqual(
            [a.text() for a in sub.actions()],
            [text for _key, text, _default in GROUP_MSG_OPTIONS],
        )
        blocked = next(a for a in sub.actions() if a.text() == "阻止一切该群的消息")
        self.assertTrue(blocked.isChecked(), "勾选态必须来自真实群配置")

        menu.actions()[-1].trigger()          # 「退出该群」
        self.assertEqual(calls, ["leave"], "点「退出该群」必须真的走退出逻辑")

    def test_disabled_without_group(self) -> None:
        from linx.ui.group_chat import build_group_node_menu

        menu = build_group_node_menu(
            None, None,
            on_chat=lambda: None, on_files=lambda: None,
            on_profile=lambda: None, on_members=lambda: None,
            on_option=lambda k, c: None, on_leave=lambda: None,
        )
        self.addCleanup(menu.deleteLater)
        for act in menu.actions():
            if act.isSeparator():
                continue
            self.assertFalse(act.isEnabled(), f"{act.text()} 没群时应置灰")


class TestGroupLeave1819(unittest.TestCase):
    """★ 1.8.19（§2.106）：退出该群要真的发 `0xC8`，不能只删本地那一行。

    形状依据 2026-11-07 抓包（§2.97）：明文
    ``QUNMSGMARK#<gid>_<seq>#(主机名)(MAC) 离开了此群.``，**不带字体标记**，
    封套第 6 段 = 80（同一条样本）。长度对得上 = 明文没多也没少字段。
    """

    def test_datagram_matches_original_sample_length(self) -> None:
        from linx.protocol import group_message as gmsg

        body = gmsg.build_leave_text("DESKTOP-SG7APHV", "00155D011501")
        self.assertEqual(body, "(DESKTOP-SG7APHV)(00155D011501) 离开了此群.")
        data = gmsg.build_datagram(
            "haha", "DESKTOP-SG7APHV", "00155D011501", "ee13fa0e",
            30108790, body, command=gmsg.CMD_GROUP_LEAVE, font_mark="",
        )
        seg6 = data.split(b"#")[5].split(b"#")[0]
        self.assertEqual(seg6, b"80", "封套第 6 段要和原版实测的 80 一致")
        msg = gmsg.parse_datagram(data)
        self.assertIsNotNone(msg)
        self.assertEqual(msg.command, gmsg.CMD_GROUP_LEAVE)
        self.assertNotIn(b"{/font;", msg.plain, "0xC8 明文不带字体标记")
        self.assertEqual(msg.text, body)


class TestLeaveGroupWiring(_EngineCase):
    """退出群 = 发 0xC8 + 摘掉本地群。顺序反了就构不出包。"""

    def setUp(self) -> None:
        super().setUp()
        self.online(ALICE, BOB)

    def test_leave_sends_0xc8_then_removes_group(self) -> None:
        from linx.protocol import group_message as gmsg

        group = self.make_group(members=(ALICE, BOB))
        sent: list[bytes] = []
        self.engine.service.transport.send_multicast = (
            lambda data, addr: sent.append(data) or True
        )
        self.assertTrue(self.engine.leave_group(group["id"]))
        self.assertEqual(len(sent), 1, "退群必须往群里发一条 0xC8")

        msg = gmsg.parse_datagram(sent[0])
        self.assertIsNotNone(msg)
        self.assertEqual(msg.command, gmsg.CMD_GROUP_LEAVE)
        host, mac, tail = gmsg.parse_leave_text(msg.text)
        # ★ 1.8.20：身份必须是**真网卡 MAC**，与 0xC6 成员上报同一个身份。
        #   原版那条 160 字节样本里，封套第 3 段与明文里的 MAC 逐字节相同；
        #   用群身份串（首字节置本地管理位）会让对端在成员表里找不到这个人。
        from linx.net.transport import primary_mac

        self.assertEqual(mac, primary_mac())
        self.assertEqual(msg.key, primary_mac(), "封套第 3 段也要是同一个 MAC")
        self.assertEqual(tail, "离开了此群.")
        self.assertIsNone(
            groups_mod.find(self.engine.groups(), group["id"]),
            "本地群必须被摘掉",
        )

    def test_leave_without_wire_gid_still_removes_locally(self) -> None:
        group = self.make_group(members=(ALICE,))
        group["wire_gid"] = ""
        self.assertFalse(self.engine.leave_group(group["id"]),
                         "没有群标识就发不出去，要如实返回 False")
        self.assertIsNone(groups_mod.find(self.engine.groups(), group["id"]))


class TestDialogFontMetrics(unittest.TestCase):
    def test_pixel_layout_dialogs_use_9pt_off_windows(self) -> None:
        """Linux 缺省 10pt 会把 9pt 像素布局里的按钮文字挤出框外。"""
        from PySide6.QtGui import QFont
        from PySide6.QtWidgets import QDialog

        from linx.ui.group_panels import _use_pixel_font

        _qapp()
        dlg = QDialog()
        font = QFont()
        font.setPointSize(10)
        dlg.setFont(font)
        _use_pixel_font(dlg)
        self.assertEqual(dlg.font().pointSize(), 10 if sys.platform == "win32" else 9)
