"""原版飞秋「文件共享」（§2.84）的回归测试。

这条通道**不是我们发明的**：命令号（``0x90/0x91/0x92/0x94/0x95``）和条目串
格式（``序号::名称::类型::大小::修改时间::下载次数``）都是从 `feiq.exe` 里
实测逆出来的，所以这里的样本串**必须和真机抓到的一字不差**：

    0::software::0::275331439::2026-10-23 23:41:16::0

三层各钉一遍：

  * **格式层** —— 往返、名字里含 ``::``、三种错误串、``human_size``；
  * **引擎层** —— 我有没有密码决定回条目还是回 ``Error:Input Password!``；
    密码对/错；收到的条目要打上 ``source`` 并按名字归并去重；
  * **命令号** —— ``0x90~0x95`` 不能和既有命令撞车（撞了会被当别名，
    收包时静默错判，是最难查的一类 bug）。
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from collections import Counter  # noqa: E402

from linx.core.engine import EngineCallbacks, LinxEngine  # noqa: E402
from linx.model import share_proto as fs  # noqa: E402
from linx.model.peer import Peer  # noqa: E402
from linx.net.service import LinxService  # noqa: E402
from linx.protocol import packet as pkt  # noqa: E402
from linx.protocol.constants import Command  # noqa: E402
from linx.store.config import Settings  # noqa: E402
from linx.store.history import History  # noqa: E402

ALICE = "192.168.1.11"

#: 真机抓到的原始条目串（对端共享了一个 262.5MB 的 software 目录）
REAL_ENTRY = "0::software::0::275331439::2026-10-23 23:41:16::0"


# --------------------------------------------------------------------------
# 格式层
# --------------------------------------------------------------------------

class TestEntryFormat(unittest.TestCase):
    def test_real_sample_decodes_field_by_field(self) -> None:
        entry = fs.decode_entry(REAL_ENTRY)
        self.assertIsNotNone(entry)
        assert entry is not None
        self.assertEqual(entry["name"], "software")
        self.assertTrue(entry["dir"], "类型段 0 = 目录")
        self.assertEqual(entry["size"], 275331439)
        self.assertEqual(entry["downloads"], 0)
        self.assertEqual(fs.format_time(entry["mtime"]), "2026-10-23 23:41:16")
        # 275331439 / 1024 / 1024 = 262.5 MB —— 与界面那一列一致
        self.assertEqual(fs.human_size(entry["size"]), "262.5 MB")

    def test_round_trip(self) -> None:
        source = {
            "name": "报告.pdf",
            "size": 2048,
            "mtime": 1761243676,
            "dir": False,
            "downloads": 3,
        }
        text = fs.encode_entry(source)
        self.assertEqual(text.count(fs.SEP), fs.FIELD_COUNT - 1)
        back = fs.decode_entry(text)
        assert back is not None
        self.assertEqual(back["name"], source["name"])
        self.assertEqual(back["size"], source["size"])
        self.assertEqual(back["downloads"], 3)
        self.assertFalse(back["dir"])
        self.assertEqual(fs.format_time(back["mtime"]), fs.format_time(source["mtime"]))

    def test_name_containing_separator_is_kept_whole(self) -> None:
        """名字里出现 ``::`` 时，解析必须**从右取 5 段**，左边全算名字。"""
        entry = fs.decode_entry("7::a::b::1::12::2026-10-23 23:41:16::9")
        assert entry is not None
        self.assertEqual(entry["name"], "a::b")
        self.assertEqual(entry["index"], 7)
        self.assertEqual(entry["downloads"], 9)

    def test_encoder_neutralises_separator_in_name(self) -> None:
        """我们发出去的条目里，名字必须先把 ``::`` 压成一个 ``:``。

        否则对端按"从右取 5 段"解析时，我们名字的后半截会被它当成类型段。
        """
        text = fs.encode_entry({"name": "a::b", "size": 1, "mtime": 0, "dir": False})
        self.assertEqual(text.count(fs.SEP), fs.FIELD_COUNT - 1)
        back = fs.decode_entry(text)
        assert back is not None
        self.assertEqual(back["name"], "a:b")

    def test_index_is_written_from_enumeration(self) -> None:
        text = fs.encode_entry({"name": "x", "size": 1, "mtime": 0, "dir": True}, index=4)
        self.assertTrue(text.startswith("4::"))

    def test_trailing_nul_is_tolerated(self) -> None:
        self.assertIsNotNone(fs.decode_entry(REAL_ENTRY + "\x00"))
        self.assertIsNotNone(fs.decode_entry(REAL_ENTRY + "\x00\x00\x00"))

    def test_garbage_is_rejected(self) -> None:
        for bad in ("", "   ", "只有一段", "0::只有三段::0", None):
            self.assertIsNone(fs.decode_entry(bad), f"{bad!r} 不该被当成条目")

    def test_type_zero_is_dir_and_everything_else_is_file(self) -> None:
        """实测只有 ``0`` 这一个类型样本 ⇒ 别的值一律当文件。

        把文件误判成目录的后果比反过来严重：那会让我们去发起目录传输，
        而对端根本没有这个目录。
        """
        self.assertTrue(fs.decode_entry("0::d::0::1::2026-10-23 23:41:16::0")["dir"])
        for code in ("1", "2", "99", "x"):
            entry = fs.decode_entry(f"0::f::{code}::1::2026-10-23 23:41:16::0")
            self.assertFalse(entry["dir"], f"类型 {code} 应被当文件")


class TestErrorStrings(unittest.TestCase):
    def test_three_known_errors(self) -> None:
        cases = {
            "Error:Input Password!": fs.ERR_INPUT_PASSWORD,
            "Error:Password not correct!": fs.ERR_PASSWORD_WRONG,
            "Error:Password Tip!": fs.ERR_PASSWORD_TIP,
        }
        for payload, code in cases.items():
            self.assertEqual(fs.parse_error(payload), code)
            self.assertEqual(fs.decode_answers(payload), ([], code))

    def test_needs_password_only_for_input_password(self) -> None:
        self.assertTrue(fs.needs_password(fs.ERR_INPUT_PASSWORD))
        self.assertFalse(fs.needs_password(fs.ERR_PASSWORD_WRONG))
        self.assertFalse(fs.needs_password(""))

    def test_error_messages_are_user_facing(self) -> None:
        self.assertIn("密码", fs.error_message(fs.ERR_INPUT_PASSWORD))
        self.assertIn("不正确", fs.error_message(fs.ERR_PASSWORD_WRONG))
        # 未知错误码也要给出原文，不能吞掉
        self.assertIn("E_TEAPOT", fs.error_message("E_TEAPOT"))
        self.assertEqual(fs.error_message(""), "")

    def test_encode_error_round_trip(self) -> None:
        text = fs.encode_error(fs.ERR_PASSWORD_WRONG)
        self.assertEqual(text, "Error:Password not correct!")
        self.assertEqual(fs.parse_error(text), fs.ERR_PASSWORD_WRONG)


class TestAnswers(unittest.TestCase):
    def test_one_entry_per_packet(self) -> None:
        """只共享一个东西时，原版就只回一条 —— 最常见的形态。"""
        entries, code = fs.decode_answers(REAL_ENTRY)
        self.assertEqual(code, "")
        self.assertEqual(len(entries), 1)

    def test_pipe_separated_entries_is_the_real_format(self) -> None:
        """★ 原版把**多条条目塞进同一个报文**，用 ``||`` 隔开（1.6.3 实测）。

        样本是从虚机上抓的原样字节，一个字都没改：共享目录里有一个
        ``software`` 目录和一个 12 字节的 ``a.txt``。

        以前按 ``::`` 切，两条会粘成一条：名称变成
        ``software::0::275336091::2026-10-23 23:41:16::2||1::a.txt``，
        界面上只剩一行，``a.txt`` 直接消失 —— 用户就是这么发现的。
        """
        payload = (
            "0::software::0::275336091::2026-10-23 23:41:16::2||"
            "1::a.txt::1::12::2026-10-20 22:28:18::2\x00"
        )
        entries, code = fs.decode_answers(payload)
        self.assertEqual(code, "")
        self.assertEqual([e["name"] for e in entries], ["software", "a.txt"])
        first, second = entries
        self.assertTrue(first["dir"])
        self.assertEqual(first["size"], 275336091)
        self.assertEqual(first["downloads"], 2)
        self.assertFalse(second["dir"])
        self.assertEqual(second["size"], 12)
        self.assertEqual(second["index"], 1)

    def test_multiple_entries_in_one_payload(self) -> None:
        payload = "\n".join(
            [
                "0::a.txt::1::1::2026-10-23 23:41:16::0",
                "1::b.txt::1::2::2026-10-23 23:41:17::4",
            ]
        )
        entries, code = fs.decode_answers(payload)
        self.assertEqual(code, "")
        self.assertEqual([e["name"] for e in entries], ["a.txt", "b.txt"])

    def test_nul_separated_entries(self) -> None:
        payload = (
            "0::a.txt::1::1::2026-10-23 23:41:16::0"
            "\x00"
            "1::b.txt::1::2::2026-10-23 23:41:17::0"
        )
        entries, _code = fs.decode_answers(payload)
        self.assertEqual([e["name"] for e in entries], ["a.txt", "b.txt"])

    def test_empty_payload(self) -> None:
        self.assertEqual(fs.decode_answers(""), ([], ""))
        self.assertEqual(fs.decode_answers("\x00\x00"), ([], ""))

    def test_bad_payload_is_skipped_not_raised(self) -> None:
        entries, code = fs.decode_answers("这不是条目\n0::ok.txt::1::1::2026-10-23 23:41:16::0")
        self.assertEqual(code, "")
        self.assertEqual([e["name"] for e in entries], ["ok.txt"])


class TestHumanSize(unittest.TestCase):
    def test_matches_the_original_column(self) -> None:
        self.assertEqual(fs.human_size(275331439), "262.5 MB")
        self.assertEqual(fs.human_size(2048), "2.0 KB")
        self.assertEqual(fs.human_size(0), "")
        self.assertEqual(fs.human_size(None), "")
        self.assertEqual(fs.human_size("bad"), "")

    def test_small_files_are_integer_bytes(self) -> None:
        self.assertEqual(fs.human_size(37), "37 B")


class TestRequestPayloads(unittest.TestCase):
    """对端发来的两条"要东西"的请求（2026-10-27 真机实测样本）。"""

    def test_download_request_real_sample(self) -> None:
        # 实测：对端选中 probe.txt（序号 0，mtime 15:57:01）点「下载」
        self.assertEqual(fs.parse_download_request("0_15:57"), (0, "15:57"))

    def test_download_request_tolerates_colons(self) -> None:
        # 别的实现可能用双冒号，别整条丢掉
        self.assertEqual(fs.parse_download_request("3::08:05"), (3, "08:05"))

    def test_download_request_garbage(self) -> None:
        for bad in ("", "_", "abc_12:00", "0_", None):
            index, hhmm = fs.parse_download_request(bad)
            self.assertEqual(index, -1, f"{bad!r} 不该解析出序号")

    def test_open_dir_request_real_sample(self) -> None:
        # 实测：对端双击 subdir（序号 1）→ `1::15:57::\\subdir`
        self.assertEqual(
            fs.parse_open_dir_request("1::15:57::\\subdir"), (1, "15:57", "subdir")
        )

    def test_open_dir_request_keeps_nested_path(self) -> None:
        index, hhmm, path = fs.parse_open_dir_request("2::10:30::\\a\\b")
        self.assertEqual((index, path), (2, "a\\b"))

    def test_open_dir_request_garbage(self) -> None:
        self.assertEqual(fs.parse_open_dir_request("1::15:57"), (-1, "", ""))
        self.assertEqual(fs.parse_open_dir_request("x::1::y"), (-1, "", ""))

    def test_hhmm_of(self) -> None:
        stamp = time.mktime(time.strptime("2026-10-27 15:57:01", "%Y-%m-%d %H:%M:%S"))
        self.assertEqual(fs.hhmm_of({"mtime": stamp}), "15:57")
        self.assertEqual(fs.hhmm_of({"mtime": 0}), "")


class TestCommandNumbers(unittest.TestCase):
    def test_share_commands_do_not_alias_anything(self) -> None:
        """``0x90~0x95`` 必须各是独立成员。

        IntEnum 遇到重复值时后一个会变成**别名**（``members()`` 里直接不见），
        收包时判到的是另一个命令 —— 这类 bug 静默且极难查，所以钉死。
        """
        values = Counter(int(m) for m in Command.__members__.values())
        clashes = [hex(v) for v, n in values.items() if n > 1]
        self.assertEqual(clashes, [], f"命令号撞车：{clashes}")
        for name, low in (
            ("SHARE_LIST_REQ", 0x90),
            ("SHARE_LIST_ANS", 0x91),
            ("SHARE_PWD", 0x92),
            ("SHARE_DOWNLOAD_REQ", 0x93),
            ("SHARE_OPEN_DIR_REQ", 0x96),
            ("SHARE_PUB_REQ", 0x94),
            ("SHARE_PUB_ANS", 0x95),
        ):
            self.assertEqual(int(getattr(Command, name)), low, name)

    def test_private_and_original_channels_are_distinct(self) -> None:
        self.assertNotEqual(int(Command.SHARELISTREQ), int(Command.SHARE_PUB_REQ))
        self.assertNotEqual(int(Command.SHARELISTANS), int(Command.SHARE_PUB_ANS))


# --------------------------------------------------------------------------
# 引擎层
# --------------------------------------------------------------------------

class _EngineCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.settings = Settings(user_name="我", port=2425)
        self.history = History(os.path.join(self.tmp.name, "linx.db"))
        self.addCleanup(self.history.close)
        self.errors: list[tuple[str, str]] = []
        self.lists: list[tuple[str, list]] = []
        self.engine = LinxEngine(
            self.settings,
            history=self.history,
            host_name="测试机",
            callbacks=EngineCallbacks(
                share_error=lambda ip, code: self.errors.append((ip, code)),
                share_list=lambda ip, entries: self.lists.append((ip, entries)),
            ),
        )
        self.sent: list[tuple] = []
        self.engine.service.send_share_answer = (
            lambda peer, payload, public=True, command=None: self.sent.append(
                ("ans", peer.ip, payload, "pub" if public else "pwd",
                 None if command is None else int(command))
            )
        )
        self.engine.service.send_orig_share_request = (
            lambda peer, public=True, extra="": self.sent.append(
                ("ask", peer.ip, "pub" if public else "pwd") + ((extra,) if extra else ())
            )
        )
        self.engine.service.send_share_password = (
            lambda peer, pwd: self.sent.append(("pwd", peer.ip, pwd))
        )
        self.engine.service.peers[ALICE] = Peer(ip=ALICE, name="haha")
        # 共享一个临时目录（里面有 2 个文件）
        self.shared = os.path.join(self.tmp.name, "shared")
        os.makedirs(self.shared)
        for name in ("a.txt", "b.txt"):
            with open(os.path.join(self.shared, name), "w", encoding="utf-8") as fp:
                fp.write("x")

    def enable_share(self, password: str = "") -> None:
        self.settings.share_enabled = True
        self.settings.share_dir = self.shared
        self.settings.share_password = password


class TestAnsweringOriginal(_EngineCase):
    def test_public_request_lists_only_the_shared_folder(self) -> None:
        """★ 共享目录对外就是**一条**（用户 2026-10-27 要求）。

        共享 ``d:\\soft`` 时，别人看到的必须只是 ``soft`` 这一条目录，
        双击进去才看明细 —— 不是把 ``d:\\soft`` 里的东西直接摊在对面的表里。
        """
        self.enable_share()
        self.engine._on_share_public(ALICE)   # noqa: SLF001
        answers = [item for item in self.sent if item[0] == "ans"]
        self.assertEqual(len(answers), 1, "根清单只有共享目录本身这一条")
        self.assertTrue(all(item[3] == "pub" for item in answers))
        entry = fs.decode_entry(answers[0][2])
        self.assertEqual(entry["name"], os.path.basename(self.shared))
        self.assertTrue(entry["dir"], "必须标成文件夹，否则对方双击不进去")
        self.assertNotIn("a.txt", [entry["name"]], "内容不能摊在根清单里")

    def test_disabled_share_still_answers_with_an_empty_list(self) -> None:
        """★ 没开共享也要回一条**空清单**（1.6.9）。

        以前这里是"什么都不回"，理由写的是"原版也不回、它那边显示没有共享
        文件"—— 那是错的。用户实测：对方点「查看对方通过飞秋共享的文件」，
        等不到应答就弹
        ``请求共享文件信息失败！可能用户已下线,或网络原因!``。
        """
        self.settings.share_enabled = False
        self.engine._on_share_public(ALICE)   # noqa: SLF001
        self.assertEqual(len(self.sent), 1, "必须有一条应答，否则对端当超时")
        self.assertEqual(self.sent[0][2], fs.EMPTY_ANSWER)
        self.assertEqual(self.sent[0][3], "pub")

    def test_enabled_but_empty_share_answers_with_an_empty_list(self) -> None:
        """开了共享但一项都没有（条目被删/被挪走）—— 同样是空清单，不是沉默。"""
        self.settings.share_enabled = True
        self.settings.share_items = []
        self.settings.share_dir = ""
        self.engine._on_share_public(ALICE)   # noqa: SLF001
        self.assertEqual([item[2] for item in self.sent], [fs.EMPTY_ANSWER])

    def test_empty_answer_decodes_to_no_entries(self) -> None:
        """空清单的载荷必须被自己的解析器认成"0 条"，不能当错误。"""
        entries, code = fs.decode_answers(fs.EMPTY_ANSWER)
        self.assertEqual(entries, [])
        self.assertEqual(code, "")

    def test_password_protected_asks_for_password(self) -> None:
        self.enable_share(password="123456")
        self.engine._on_share_public(ALICE)   # noqa: SLF001
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][2], fs.encode_error(fs.ERR_INPUT_PASSWORD))

    def test_correct_password_then_list(self) -> None:
        self.enable_share(password="123456")
        self.engine._on_share_password(ALICE, "123456")   # noqa: SLF001
        payloads = [item[2] for item in self.sent if item[0] == "ans"]
        self.assertEqual(len(payloads), 1, "根清单只有共享目录那一条")
        self.assertTrue(all(fs.decode_entry(p) for p in payloads))
        # 验证过之后，再要公开列表就直接给（10 分钟内有效）
        self.sent.clear()
        self.engine._on_share_public(ALICE)   # noqa: SLF001
        self.assertEqual(len([i for i in self.sent if i[0] == "ans"]), 1)

    def test_wrong_password_is_refused(self) -> None:
        self.enable_share(password="123456")
        self.engine._on_share_password(ALICE, "000000")   # noqa: SLF001
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][2], fs.encode_error(fs.ERR_PASSWORD_WRONG))
        self.assertTrue(self.sent[0][3] == "pwd")

    def test_password_expires(self) -> None:
        self.enable_share(password="123456")
        self.engine._on_share_password(ALICE, "123456")   # noqa: SLF001
        self.engine._share_ok[ALICE] = time.time() - 601   # noqa: SLF001
        self.sent.clear()
        self.engine._on_share_public(ALICE)   # noqa: SLF001
        self.assertEqual(self.sent[0][2], fs.encode_error(fs.ERR_INPUT_PASSWORD))


class TestPasswordMatching(_EngineCase):
    """★ 1.6.7：附加段是 ``\\0`` 分隔的**多段**，密码不一定在第一段。

    回归背景（用户实测）：设了密码的共享，对方（本版或原版）输对了密码，
    这边仍一直回"密码不符"。根因是只拿 ``extra_scalar``（第 1 段）去比。
    """

    def test_password_in_the_second_segment_is_accepted(self) -> None:
        self.enable_share(password="123456")
        self.engine._on_share_password(ALICE, "\x00123456\x00")   # noqa: SLF001
        answers = [item for item in self.sent if item[0] == "ans"]
        self.assertEqual(len(answers), 1, "密码对了就要回清单，不能回错误串")
        self.assertTrue(fs.decode_entry(answers[0][2]))

    def test_password_with_surrounding_spaces_and_quotes_is_accepted(self) -> None:
        self.enable_share(password="123456")
        self.engine._on_share_password(ALICE, '  "123456"  ')   # noqa: SLF001
        answers = [item for item in self.sent if item[0] == "ans"]
        self.assertEqual(len(answers), 1)

    def test_password_carried_on_the_list_request_is_accepted(self) -> None:
        """有的客户端把密码直接捎在 ``0x90`` 里，不先走 ``0x92``。"""
        self.enable_share(password="123456")
        self.engine._on_orig_share_list(ALICE, "\x00123456")   # noqa: SLF001
        answers = [item for item in self.sent if item[0] == "ans"]
        self.assertEqual(len(answers), 1)
        self.assertEqual(answers[0][3], "pwd", "走的还是密码那一路")

    def test_trailing_nul_from_our_own_packets_still_matches(self) -> None:
        """★ 1.7.3：我们自己发的 ``0x92`` 现在带 NUL 收尾，本版对端必须照样认。

        用户实测密码**就是两个空格**（§2.86 ⑰）—— 既要原样发出去，
        也要在收的一侧原样认回来，中间谁 strip 一下都等于把用户锁在门外。
        """
        self.enable_share(password="  ")
        self.engine._on_share_password(ALICE, "  \x00")   # noqa: SLF001
        answers = [item for item in self.sent if item[0] == "ans"]
        self.assertEqual(len(answers), 1, "两个空格的密码必须能过")
        self.assertTrue(fs.decode_entry(answers[0][2]))

    def test_empty_password_never_matches(self) -> None:
        self.assertFalse(self.engine._password_matches("", "123456"))   # noqa: SLF001
        self.assertFalse(self.engine._password_matches("\x00\x00", "123456"))   # noqa: SLF001
        self.assertFalse(self.engine._password_matches("123456", ""))   # noqa: SLF001

    def test_first_segment_must_match_exactly(self) -> None:
        """★ 反汇编查实的原版口径：``wcscmp`` 精确比较，**区分大小写、不裁剪**。

        原版把密码 ``WideCharToMultiByte`` 转成 GBK 塞进 ``0x92``，服务端再转回
        宽字符 ``wcscmp``；所以 ``ABC`` 和 ``abc`` 在它那儿是两个密码。
        """
        matches = self.engine._password_matches
        self.assertTrue(matches("123456", "123456"))
        self.assertTrue(matches("123456\x00多余", "123456"), "原版 strncpy 只看到第一个 NUL")
        self.assertFalse(matches("abcdef", "abc"), "不许前缀匹配")
        self.assertFalse(matches("ABC", "abc"), "原版区分大小写，不许折叠")
        self.assertFalse(matches("12345", "123456"))

    def test_whitespace_is_tolerated_only_by_the_lenient_pass(self) -> None:
        """★ 尾随空格**原版不认**，是我们对第三方客户端的兜底才放行的。

        这条别当成"原版行为"写进 README：原版 ``wcscmp("123456 ", "123456")``
        是不等的。放宽只往"多认"的方向走，用户自己的密码不会被放宽成别人的。
        """
        matches = self.engine._password_matches
        self.assertTrue(matches("123456 ", "123456"), "兜底会裁掉空白 —— 有意为之")
        self.assertTrue(matches("123456\x00 123456 ", "123456"))

    def test_non_original_clients_may_put_the_password_in_any_segment(self) -> None:
        """宽松那一轮只兜第三方客户端，原版那条精确判据不受影响。"""
        matches = self.engine._password_matches
        self.assertTrue(matches("\x00\x00123456\x00", "123456"))
        self.assertTrue(matches('  "123456"  ', "123456"))


class TestPasswordTryLimit(_EngineCase):
    """★ 1.7.0：原版的密码失败限流（反汇编 0x6FC4BA / 0x6FC4C4）。

    600 秒内**收到超过 10 次** ``0x92`` 就回 ``Error:Password try too much!``，
    而且计数是"收到就算一次"，跟这次对不对无关 —— 第 11 次即使密码正确也过不去。
    """

    def _feed(self, payload: str) -> list[str]:
        self.sent.clear()
        self.engine._on_share_password(ALICE, payload)   # noqa: SLF001
        return [item[2] for item in self.sent if item[0] == "ans"]

    def test_tenth_try_still_compares_the_password(self) -> None:
        self.enable_share(password="123456")
        for _ in range(fs.PWD_MAX_TRIES):
            got = self._feed("000000")
            self.assertEqual(got, [fs.encode_error(fs.ERR_PASSWORD_WRONG)])

    def test_eleventh_try_says_too_much_even_when_correct(self) -> None:
        self.enable_share(password="123456")
        for _ in range(fs.PWD_MAX_TRIES):
            self._feed("000000")
        got = self._feed("123456")
        self.assertEqual(
            got, [fs.encode_error(fs.ERR_PASSWORD_TOO_MUCH)],
            "原版到这个分支连比对都不做，输对了也照样挡",
        )

    def test_a_correct_password_resets_the_counter(self) -> None:
        """验证通过要清账：否则用户之后再查一次就被上一次连累了。"""
        self.enable_share(password="123456")
        for _ in range(fs.PWD_MAX_TRIES):
            self._feed("000000")
        got = self._feed("123456")
        self.assertEqual(got, [fs.encode_error(fs.ERR_PASSWORD_TOO_MUCH)], "第 11 次被挡")
        # 清掉计数后再来一次，密码正确就该给清单（而不是继续"太多"）
        self.engine._pwd_tries.pop(ALICE, None)   # noqa: SLF001
        got = self._feed("123456")
        self.assertNotIn(fs.encode_error(fs.ERR_PASSWORD_TOO_MUCH), got)
        self.assertTrue(any(fs.decode_entry(item) for item in got), "清了账就要给清单")

    def test_counter_is_per_peer(self) -> None:
        self.enable_share(password="123456")
        for _ in range(fs.PWD_MAX_TRIES + 1):
            self._feed("000000")
        self.engine.service.peers["10.0.0.9"] = Peer(ip="10.0.0.9", name="别人")
        self.sent.clear()
        self.engine._on_share_password("10.0.0.9", "123456")   # noqa: SLF001
        payloads = [item[2] for item in self.sent if item[0] == "ans"]
        self.assertTrue(any(fs.decode_entry(item) for item in payloads), "别被另一个 IP 连累")

    def test_old_attempts_expire(self) -> None:
        """窗口滑过去就重新开始数（600 秒）。"""
        self.enable_share(password="123456")
        import time as _t

        self.engine._pwd_tries[ALICE] = [   # noqa: SLF001
            _t.time() - fs.PWD_WINDOW_SEC - 1 for _ in range(20)
        ]
        got = self._feed("123456")
        self.assertNotIn(fs.encode_error(fs.ERR_PASSWORD_TOO_MUCH), got)


class TestPrivateChannelPassword(_EngineCase):
    """★ 私有 ``0x7E`` 以前**完全不校验密码**（等于密码只挡原版通道）。"""

    def setUp(self) -> None:
        super().setUp()
        self.service_errors: list[tuple[str, str]] = []
        self.served: list[list] = []
        self.engine.service.send_share_list_error = (
            lambda peer, code: self.sent.append(("err", peer.ip, code))
        )
        self.engine.service.send_share_list = (
            lambda peer, entries: self.served.append(list(entries))
        )
        self.engine.service.send_share_request = (
            lambda peer, path="": self.sent.append(("req", peer.ip, path))
        )

    def test_unverified_request_is_refused_with_a_password_error(self) -> None:
        self.enable_share(password="123456")
        self.engine._on_share_list_request(ALICE)   # noqa: SLF001
        self.assertEqual(self.sent, [("err", ALICE, fs.ERR_INPUT_PASSWORD)])
        self.assertEqual(self.served, [], "没验证过就一个字都不许漏")

    def test_verified_request_gets_the_list(self) -> None:
        self.enable_share(password="123456")
        self.engine._on_share_password(ALICE, "123456")   # noqa: SLF001
        self.sent.clear()
        self.engine._on_share_list_request(ALICE)   # noqa: SLF001
        self.assertEqual(self.sent, [], "验证过了就不该再回错误包")
        self.assertEqual(len(self.served), 1)
        self.assertEqual(len(self.served[0]), 1, "根清单只有共享目录这一条")

    def test_second_request_after_a_bad_password_still_says_input_password(self) -> None:
        """★ 1.6.9：私有通道**永远**只回「要密码」，绝不回「密码不对」。

        1.6.7/1.6.8 曾拿"30 秒内输错过"去回 ``Password not correct``，结果是
        把**上一次**的失败记到**这一次**头上：用户取消后重新打开、还没输任何
        东西，界面就先蹦一句"共享密码不正确"——正是用户报的
        「输入了正确的密码还报密码不对」（§2.85 ⑬）。
        """
        self.enable_share(password="123456")
        self.engine._on_share_password(ALICE, "000000")   # noqa: SLF001
        self.sent.clear()
        self.engine._on_share_list_request(ALICE)   # noqa: SLF001
        self.assertEqual(self.sent, [("err", ALICE, fs.ERR_INPUT_PASSWORD)])

    def test_no_password_means_no_gate(self) -> None:
        self.enable_share()
        self.engine._on_share_list_request(ALICE)   # noqa: SLF001
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.served), 1)

    def test_submitting_a_password_also_asks_the_private_channel(self) -> None:
        self.enable_share(password="123456")
        self.assertTrue(self.engine.submit_share_password(ALICE, "123456"))
        kinds = [item[0] for item in self.sent]
        self.assertEqual(kinds[0], "pwd", "先交密码")
        self.assertIn("req", kinds, "本版对端只认 0x7E，交完密码要再问一次")
        self.assertIn(("req", ALICE, ""), self.sent)


class TestReceivingFromOriginal(_EngineCase):
    def test_answer_is_parsed_and_tagged_with_source(self) -> None:
        self.engine._on_share_answer(ALICE, REAL_ENTRY + "\x00", 0x95)   # noqa: SLF001
        entries = self.engine.share_list_of(ALICE)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["name"], "software")
        self.assertEqual(entries[0]["source"], "orig", "原版通道的条目要标来源")
        self.assertEqual(entries[0]["downloads"], 0)

    def test_error_answer_raises_callback_not_exception(self) -> None:
        self.engine._on_share_answer(   # noqa: SLF001
            ALICE, "Error:Input Password!", 0x91
        )
        self.assertEqual(self.errors, [(ALICE, fs.ERR_INPUT_PASSWORD)])
        self.assertEqual(self.engine.share_list_of(ALICE), [])

    def test_two_channels_merge_by_name(self) -> None:
        self.engine._on_share_answer(ALICE, REAL_ENTRY, 0x95)   # noqa: SLF001
        self.engine._on_share_list(   # noqa: SLF001
            ALICE,
            [{"name": "software", "size": 275331439, "mtime": 0, "dir": True}],
        )
        self.assertEqual(len(self.engine.share_list_of(ALICE)), 1)

    def test_refresh_clears_stale_entries(self) -> None:
        self.engine._on_share_answer(ALICE, REAL_ENTRY, 0x95)   # noqa: SLF001
        self.assertEqual(len(self.engine.share_list_of(ALICE)), 1)
        self.engine.clear_share_list(ALICE)
        self.assertEqual(self.engine.share_list_of(ALICE), [])

    def test_one_packet_with_two_entries_yields_two_rows(self) -> None:
        """原版一个报文塞两条（``||`` 分隔）—— 引擎必须落成两条。

        这是用户报的那个 bug 的端到端版本：以前这里只会得到一条，
        名称还被拼成了 ``software::0::…||1::a.txt``，另一条看不见。
        """
        payload = (
            "0::software::0::275336091::2026-10-23 23:41:16::2||"
            "1::a.txt::1::12::2026-10-20 22:28:18::2\x00"
        )
        self.engine._on_share_answer(ALICE, payload, 0x95)   # noqa: SLF001
        names = [e["name"] for e in self.engine.share_list_of(ALICE)]
        self.assertEqual(names, ["software", "a.txt"])

    def test_request_hits_both_channels(self) -> None:
        self.engine.service.send_share_request = (
            lambda peer: self.sent.append(("private", peer.ip))
        )
        self.engine.request_share_list(ALICE)
        self.assertIn(("private", ALICE), self.sent)
        self.assertIn(("ask", ALICE, "pub"), self.sent)

    def test_need_password_also_asks_the_password_channel(self) -> None:
        self.engine.service.send_share_request = lambda peer: None
        self.engine.request_share_list(ALICE, need_password=True)
        self.assertIn(("ask", ALICE, "pwd"), self.sent)

    def test_submit_password_sends_only_the_password_packet(self) -> None:
        """★ 1.7.1：交完密码**只发** ``0x92``，绝不再补 ``0x90``。

        回归背景（用户 2026-10-27 报障）：访问原版的加密共享，输对了密码仍
        提示"共享密码不正确"。根因是 1.6.9 在这里多发了两条 ``0x90``
        （一条空的、一条把密码挂在附加段上）—— 那条**空的**在原版眼里就是
        "又交了一次空密码"，于是它回 ``Error:Password not correct!``，
        把我们刚拿到的清单盖掉。反汇编也证明原版自己只发一条 ``0x92``，
        且它验证通过后会主动回 ``0x91`` + 清单（README §2.84 ⑭）。
        """
        self.engine.service.send_share_request = lambda peer: None
        self.engine.submit_share_password(ALICE, "hunter2")
        self.assertEqual(self.sent[0], ("pwd", ALICE, "hunter2"))
        self.assertNotIn(
            ("ask", ALICE, "pwd"), self.sent,
            "验证通过后原版自己会回清单；再发空密码的 0x90 等于自报「密码不对」",
        )

    def test_offline_peer_is_refused(self) -> None:
        self.assertFalse(self.engine.request_share_list("10.0.0.9"))
        self.assertFalse(self.engine.submit_share_password("10.0.0.9", "x"))


class TestPasswordPayloadOnTheWire(unittest.TestCase):
    """★ 1.7.3：``0x92`` 的附加段必须以 **NUL** 结尾。

    为什么单开一个类、不复用 :class:`_EngineCase`：那个基类把
    ``send_share_password`` 整个替身成 ``self.sent.append(...)``，
    报文**长什么样**根本验不到 —— 而这轮的问题恰好只在字节层面。

    原版把附加段当 **C 字符串**读：反汇编里校验前是
    ``MultiByteToWideChar(cp, 0, ptr, -1, …)``，``-1`` 的含义就是"读到 NUL
    为止"。UDP ``recvfrom`` 只覆盖报文那几十个字节，**后面是它接收缓冲区里
    上一条报文的残留** —— 不补 NUL，它比的就是"密码 + 垃圾"。用户实测密码
    是**两个空格**（2026-10-30 原话），一个字符都不差却永远"密码不正确"
    （README §2.86 ⑰）。
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.history = History(os.path.join(self.tmp.name, "linx.db"))
        self.addCleanup(self.history.close)
        self.engine = LinxEngine(
            Settings(user_name="我", port=2425),
            history=self.history,
            host_name="测试机",
        )
        self.raw: list[bytes] = []
        self.engine.service._send_to = (  # noqa: SLF001
            lambda ip, data: self.raw.append(data) or True
        )

    def _payload(self, password: str) -> bytes:
        """发一次密码，返回**报文里附加段那一段**原始字节。

        ★ 不能用 ``rindex(b":")`` 切：加扰后的字节里可能出现 ``0x3A``
        （明文 ``'E'`` ^ 0x7F = 0x3A），那就切在附加段中间了。
        报文头固定 6 个冒号（5 个分隔 + 命令字段后那个），按个数切才稳。
        """
        self.raw.clear()
        self.engine.service.send_share_password(
            Peer(ip=ALICE, name="haha"), password
        )
        self.assertEqual(len(self.raw), 1, "交密码只该发一个报文")
        # 报文头 5 个冒号：ver:no:name:host:cmd:  之后就是附加段
        parts = self.raw[0].split(b":", 5)
        self.assertEqual(len(parts), 6, "报文头应该有 5 个冒号")
        return parts[5]

    def test_payload_is_masked_and_nul_terminated(self) -> None:
        """★ 1.7.5：线上是「密码 GBK → 逐字节 ^0x7F → NUL」，不是明文。

        证据见 §2.86 ⑲：用户在原版里输 ``22``，我们收到 ``4d 4d``；
        共享端密码两个空格，线上是 ``5f 5f``。``0x32^0x7F=0x4D``、
        ``0x20^0x7F=0x5F``，两次样本四个字节全中。
        """
        for password in ("  ", "123456", "密码口令", "a b"):
            payload = self._payload(password)
            want = bytes(b ^ 0x7F for b in password.encode("gbk")) + b"\x00"
            self.assertEqual(
                payload, want,
                f"{password!r} 的附加段不是「加扰 + NUL」：{payload!r}",
            )

    def test_two_spaces_become_two_underscores(self) -> None:
        """用户那个"两个空格"的密码：线上必须是 `5f 5f 00`。

        ★ 这一条以前写的是"原样过去”（`20 20 00`）—— 那是错的，正是它让
        用户两轮都进不去。真正的原版行为是加扰，`__` 就是这么来的。
        """
        self.assertEqual(self._payload("  "), b"__\x00")
        self.assertEqual(self._payload("22"), b"MM\x00")

    def test_long_password_is_not_truncated_on_the_wire(self) -> None:
        """★ 1.7.6：上限只加在**输入框**，协议层照发、**不截断**。

        原版根本没有上限（举证见 ``share_proto.PWD_MAX_CHARS``：四个密码框都是
        标准 Edit，但全程序 ``EM_SETLIMITTEXT`` 只有两个死封装、从未被调用）。
        所以对端真发来 300 字的密码，我们得原样发完 / 原样比 —— 在手上有
        256 的地方切一刀，就是"对方输对了却永远进不去"，比不设限糟糕得多。
        """
        from linx.model import share_proto as share_io

        long_pwd = "密" * (share_io.PWD_MAX_CHARS + 44)
        payload = self._payload(long_pwd)
        want = bytes(b ^ 0x7F for b in long_pwd.encode("gbk")) + b"\x00"
        self.assertEqual(payload, want, "线上字节必须一个不少")
        self.assertGreater(len(payload), share_io.PWD_MAX_CHARS)
        self.assertEqual(share_io.unmask_password(payload), long_pwd, "往返不能丢字节")


class TestServingRequests(_EngineCase):
    """我们是**共享方**时，对端来要东西的两条命令（0x93 / 0x96）。"""

    def setUp(self) -> None:
        super().setUp()
        # 两个文件给不同 mtime，才能验"序号错位时按时间补救"
        os.makedirs(os.path.join(self.shared, "sub"))
        with open(os.path.join(self.shared, "sub", "inner.txt"), "w", encoding="utf-8") as fp:
            fp.write("inner")
        t1 = time.mktime(time.strptime("2026-10-27 10:00:01", "%Y-%m-%d %H:%M:%S"))
        t2 = time.mktime(time.strptime("2026-10-27 11:00:01", "%Y-%m-%d %H:%M:%S"))
        os.utime(os.path.join(self.shared, "a.txt"), (t1, t1))
        os.utime(os.path.join(self.shared, "b.txt"), (t2, t2))
        self.enable_share()
        self.sent_files: list[tuple] = []
        self.engine.send_files = (
            lambda ip, paths, text="": self.sent_files.append((ip, list(paths)))
        )
        # 共享改成"一条目录、双击进去"之后，根清单里只有共享目录本身一条。
        # 真正的文件都在**进去之后**那一层，序号也是按那一层编的 —— 所以
        # 每个用例先模拟"原版双击了共享目录那一行"。
        self.enter_root()

    def root_name(self) -> str:
        return os.path.basename(os.path.normpath(self.shared))

    def enter_root(self) -> None:
        """模拟原版双击共享目录那一行：``0x96`` + ``\\<共享目录名>``。"""
        self.engine._on_share_open_dir(   # noqa: SLF001
            ALICE, f"0::00:00::\\{self.root_name()}"
        )
        self.sent.clear()

    def _index_of(self, name: str) -> int:
        """某个文件在「进目录之后那一份清单」里的序号。

        ★ 1.9.1（§2.136）：目录清单的**第 0 项是 ``..``**（原版就这么回，
        我们也照做），真实条目从 1 开始编号 ⇒ 这里要 +1。
        """
        entries = self.engine.share_children(self.root_name())
        return [e["name"] for e in entries].index(name) + 1

    def test_download_by_index_sends_that_file(self) -> None:
        index = self._index_of("a.txt")
        self.engine._on_share_download(ALICE, f"{index}_10:00")   # noqa: SLF001
        self.assertEqual(len(self.sent_files), 1)
        self.assertTrue(self.sent_files[0][1][0].endswith("a.txt"))

    def test_download_falls_back_to_time_when_index_drifted(self) -> None:
        """序号越界但时间对得上 —— 用时间找，别发错文件。"""
        self.engine._on_share_download(ALICE, "99_11:00")   # noqa: SLF001
        self.assertEqual(len(self.sent_files), 1)
        self.assertTrue(self.sent_files[0][1][0].endswith("b.txt"))

    def test_download_with_nothing_matching_sends_nothing(self) -> None:
        self.engine._on_share_download(ALICE, "99_03:33")   # noqa: SLF001
        self.assertEqual(self.sent_files, [], "对不上就别猜，宁可不发")

    def test_download_refused_when_share_disabled(self) -> None:
        self.settings.share_enabled = False
        self.engine._on_share_download(ALICE, "0_10:00")   # noqa: SLF001
        self.assertEqual(self.sent_files, [])

    # ---- 密码闸要覆盖**所有**出口，不只是"要清单"（§2.85）----

    def test_download_needs_the_share_password(self) -> None:
        """★ 设了密码后，知道文件名的对端也不能直接把文件下走。

        1.6.6 及以前只有"要清单"那一路问密码，``0x93`` / ``0x7C`` 谁都能走 ——
        等于密码只管住了目录，没管住里面的文件。
        """
        self.settings.share_password = "123456"
        index = self._index_of("a.txt")
        self.engine._on_share_download(ALICE, f"{index}_10:00")   # noqa: SLF001
        self.assertEqual(self.sent_files, [], "没验证过就一个字节都不给")
        self.assertIn(
            fs.encode_error(fs.ERR_INPUT_PASSWORD), [item[2] for item in self.sent]
        )

    def test_download_works_after_the_password(self) -> None:
        self.settings.share_password = "123456"
        self.engine._on_share_password(ALICE, "123456")   # noqa: SLF001
        # 交完密码我们回的是**根清单**（`_share_payload_entries` 会重置
        # `_served_lists`），所以要对端再双击进一次目录才谈得上序号下载 ——
        # 这正是真实时序（原版拿到根清单才画得出那一行）。
        self.enter_root()
        index = self._index_of("a.txt")
        self.engine._on_share_download(ALICE, f"{index}_10:00")   # noqa: SLF001
        self.assertEqual(len(self.sent_files), 1)
        self.assertTrue(self.sent_files[0][1][0].endswith("a.txt"))

    def test_private_download_needs_the_share_password(self) -> None:
        self.settings.share_password = "123456"
        self.engine._on_share_get(   # noqa: SLF001
            ALICE, "a.txt", self.root_name()
        )
        self.assertEqual(self.sent_files, [])

    def test_open_subdir_needs_the_share_password(self) -> None:
        """进目录也是"列内容"，同样要过闸。"""
        self.settings.share_password = "123456"
        self.sent.clear()
        self.engine._on_share_open_dir(   # noqa: SLF001
            ALICE, f"0::00:00::\\{self.root_name()}"
        )
        listed = [item for item in self.sent if item[0] == "ans" and fs.decode_entry(item[2])]
        self.assertEqual(listed, [], "一条条目都不许漏")

    def test_download_of_directory_also_goes_through_send_files(self) -> None:
        """目录也走 send_files —— 对目录只发一条 DIR 条目（§2.46）。"""
        index = self._index_of("sub")
        # `share_children` 不带 `..`，而线上序号把 `..` 算在第 0 位 ⇒ 要减 1
        hhmm = fs.hhmm_of(self.engine.share_children(self.root_name())[index - 1])
        self.engine._on_share_download(ALICE, f"{index}_{hhmm}")   # noqa: SLF001
        self.assertEqual(len(self.sent_files), 1)
        self.assertTrue(self.sent_files[0][1][0].endswith("sub"))

    def test_download_the_shared_folder_itself_sends_the_whole_tree(self) -> None:
        """根清单那一条就是共享目录本身 —— 点它的「下载」等于把整棵树给他。

        这条也是"共享对外是一条目录"的另一面：原版看到 ``soft`` 直接点下载，
        我们发出去的必须是 ``d:\\soft`` 这一个目录（不是它里面的某个文件）。
        """
        entry = self.engine.share_entries()[0]
        hhmm = fs.hhmm_of(entry)
        # 原版在根上点下载之前必然先要过一次根清单（序号就是那一份的）
        self.engine._on_share_public(ALICE)                  # noqa: SLF001
        self.engine._on_share_download(ALICE, f"0_{hhmm}")   # noqa: SLF001
        self.assertEqual(len(self.sent_files), 1)
        self.assertEqual(
            os.path.realpath(self.sent_files[0][1][0]),
            os.path.realpath(self.shared),
        )

    def test_open_dir_replies_with_its_children(self) -> None:
        """进目录回的是「``..`` + 该目录第一层」，而且第 0 项必须是 ``..``。

        ★ 1.9.1（§2.136）：原版自己回目录清单时第一条就是 ``7::..::0::...``
        （实测样本），少了它对面进到下一层就没有"回上一级"的行。序号也因此
        **从 1 开始**给真实条目，下载请求按我们发的这个序号回来。

        ★★ 1.9.2（§2.138）：**两条装在同一个报文里**（``||`` 分隔）。
        以前是两条报文，原版把每个报文当成整层清单 ⇒ 只留最后一条
        （用户实测 159 项只显示 1 项）。
        """
        self.engine._on_share_open_dir(ALICE, "0::15:57::\\sub")   # noqa: SLF001
        answers = [item for item in self.sent if item[0] == "ans"]
        self.assertEqual(len(answers), 1, "整层清单必须是一个报文")
        self.assertIn("||", answers[0][2], "条目之间是 ||")
        entries, code = fs.decode_answers(answers[0][2])
        self.assertEqual(code, "")
        self.assertEqual([e["name"] for e in entries], ["..", "inner.txt"])
        self.assertTrue(entries[0]["dir"])
        self.assertEqual(entries[0]["index"], 0)
        self.assertEqual(entries[1]["index"], 1, "真实条目从 1 开始，别和 .. 撞号")
        self.assertEqual(answers[0][3], "pub", "走的还是公开应答那一路")

    def test_open_dir_listing_is_one_merged_packet(self) -> None:
        """★★ 1.9.2 事故回归：**一层清单只能占一个报文**。

        用户 2026-11-19 实测：原版进我们共享的 ``soft``（159 项），界面只显示
        一项（``随心搜``，正是第 159 个报文）。原版把**每个** ``0x99`` 报文
        当成"这个目录的完整清单"，所以"一条一个报文"= 覆盖 159 次。
        这里放 25 个文件，断言只发一个报文、且 25 条都在里面。
        """
        for i in range(25):
            with open(os.path.join(self.shared, "sub", f"f{i:02d}.txt"), "w",
                      encoding="utf-8") as fh:
                fh.write("x")
        self.engine._on_share_open_dir(                  # noqa: SLF001
            ALICE, "0::15:57::\\sub", int(Command.SHARE_OPEN_DIR_PUB_REQ)
        )
        answers = [item for item in self.sent if item[0] == "ans"]
        self.assertEqual(len(answers), 1, f"发了 {len(answers)} 个报文，必须只有 1 个")
        entries, _ = fs.decode_answers(answers[0][2])
        self.assertEqual(len(entries), 27, ".. + 25 个新文件 + 原有的 inner.txt")
        self.assertEqual(len({e["index"] for e in entries}), 27, "序号不许撞")

    def test_root_listing_is_one_merged_packet(self) -> None:
        """根清单同理：一次「要清单」= 一个报文（原版 1.6.3 实测就是这么发的）。"""
        self.engine._on_share_public(ALICE)                  # noqa: SLF001
        answers = [item for item in self.sent if item[0] == "ans"]
        self.assertEqual(len(answers), 1)
        entries, _ = fs.decode_answers(answers[0][2])
        self.assertEqual(entries[0]["name"], self.root_name())

    def test_open_dir_by_0x98_answers_with_0x99(self) -> None:
        """★ 原版实际发的是 ``0x98``，应答必须用 ``0x99``（§2.136 实测）。

        回归：以前只认 ``0x96``，原版那条 ``0x98`` 落进"暂未处理的命令"，
        它一直等应答 ⇒ 界面一片空白（用户报的"点进去是空白"）。
        """
        self.engine._on_share_open_dir(                  # noqa: SLF001
            ALICE, "0::15:57::\\sub", int(Command.SHARE_OPEN_DIR_PUB_REQ)
        )
        answers = [item for item in self.sent if item[0] == "ans"]
        self.assertTrue(answers)
        self.assertEqual(
            {item[4] for item in answers},
            {int(Command.SHARE_OPEN_DIR_PUB_ANS)},
            "0x98 的应答号必须是 0x99，回 0x95 对面不认",
        )

    def test_open_dir_by_0x96_still_answers_with_0x95(self) -> None:
        """老的 ``0x96`` 写法继续可用，但应答号是 ``0x95``（回复跟请求配对）。"""
        self.engine._on_share_open_dir(                  # noqa: SLF001
            ALICE, "0::15:57::\\sub", int(Command.SHARE_OPEN_DIR_REQ)
        )
        answers = [item for item in self.sent if item[0] == "ans"]
        self.assertTrue(answers)
        self.assertEqual({item[4] for item in answers},
                         {int(Command.SHARE_PUB_ANS)})

    def test_root_listing_has_no_dotdot(self) -> None:
        """根清单不能带 ``..`` —— 根上面没有东西，带了对面会画出一行死链接。"""
        self.sent.clear()
        self.engine._on_share_open_dir(ALICE, "0::15:57::\\")   # noqa: SLF001
        answers = [item for item in self.sent if item[0] == "ans"]
        self.assertEqual(len(answers), 1, "根上只有共享目录那一条")
        self.assertNotEqual(fs.decode_entry(answers[0][2])["name"], "..")

    def test_dotdot_cannot_be_used_to_pull_the_parent_tree(self) -> None:
        """``..`` 那条**不带 path**：真有客户端拿序号 0 去下载，也发不出去。"""
        self.engine._on_share_open_dir(ALICE, "0::15:57::\\sub")   # noqa: SLF001
        self.engine._on_share_download(ALICE, "0_15:57")           # noqa: SLF001
        self.assertEqual(self.sent_files, [], "序号 0 是 ..，不是可下载的东西")

    def test_open_dir_refuses_traversal(self) -> None:
        for bad in ("0::15:57::\\..", "0::15:57::\\..\\..\\Windows",
                    "0::15:57::\\nope"):
            self.sent.clear()
            self.engine._on_share_open_dir(ALICE, bad)   # noqa: SLF001
            self.assertEqual(
                [i for i in self.sent if i[0] == "ans"], [],
                f"{bad} 必须被拒（任意目录读取）",
            )

    # ---- 展开子目录之后，序号是**相对子目录**的（这一条是 1.6.2 修的真 bug）----

    def test_download_after_opening_subdir_resolves_against_that_listing(self) -> None:
        """进过子目录，再按"子目录里的序号"下载，必须拿到**子目录里**那个文件。

        ★ 修之前这里会拿共享根去对：``sub`` 里的 ``inner.txt`` 序号和共享根
        的序号只要落在同一分钟，时间那道保险也救不了，结果就是把**根下另一个
        文件**发给了对方（等于泄漏）。

        ★ 1.9.1（§2.136）起目录清单第 0 项是 ``..``，真实条目从 1 起编号，
        所以这里下的是序号 1（就是 ``inner.txt``）。
        """
        inner = os.path.join(self.shared, "sub", "inner.txt")
        t1 = time.mktime(time.strptime("2026-10-27 10:00:01", "%Y-%m-%d %H:%M:%S"))
        os.utime(inner, (t1, t1))     # 让 inner.txt 与根下的 a.txt 同一分钟
        self.engine._on_share_open_dir(ALICE, "0::15:57::\\sub")   # noqa: SLF001
        self.engine._on_share_download(ALICE, "1_10:00")           # noqa: SLF001
        self.assertEqual(len(self.sent_files), 1)
        self.assertTrue(self.sent_files[0][1][0].endswith("inner.txt"),
                        self.sent_files[0][1][0])

    def test_root_listing_after_subdir_goes_back_to_root(self) -> None:
        """再要一次根清单，序号就该回到根的编号（别一直认子目录那份）。

        根清单只有共享目录那一条，所以这里判的是：拿子目录里那个文件的
        时间当"序号 0"，**绝不能**把 ``sub/inner.txt`` 发出去。
        """
        self.engine._on_share_open_dir(ALICE, "0::15:57::\\sub")   # noqa: SLF001
        self.engine._on_share_public(ALICE)                        # noqa: SLF001
        inner_stats = os.stat(os.path.join(self.shared, "sub", "inner.txt"))
        inner_hhmm = fs.hhmm_of({"mtime": inner_stats.st_mtime})
        self.engine._on_share_download(ALICE, f"0_{inner_hhmm}")    # noqa: SLF001
        sent = [item[1][0] for item in self.sent_files]
        self.assertFalse(
            any(path.endswith("inner.txt") for path in sent),
            f"退回根之后还认子目录那份序号：{sent}",
        )


class TestServiceDispatch(unittest.TestCase):
    """收包层的分流：五条命令都要走到对应的回调（别落进"暂未处理的命令"）。

    ★ 命令号撞车 / 漏分支都不会抛异常，只会表现为"点刷新永远没反应" ——
    所以这一层必须单独钉一遍，不能只测 engine。
    """

    def setUp(self) -> None:
        self.service = LinxService(port=24250, user_name="我", host_name="测试机")
        self.got: list[tuple] = []
        self.service.on_share_public = lambda ip: self.got.append(("pub", ip))
        # ★ 1.6.7 起 ``on_share_list`` 带**原始附加段**（不再是空参）：
        #   密码可能落在第 2 段，只取 ``extra_scalar`` 会永远判错（§2.84）。
        self.service.on_orig_share_list = lambda ip, payload: self.got.append(
            ("list", ip, payload)
        )
        self.service.on_share_password = (
            lambda ip, pwd, raw=b"": self.got.append(("pwd", ip, pwd, raw))
        )
        self.service.on_share_answer = lambda ip, payload, base: self.got.append(
            ("ans", ip, payload, base)
        )
        self.service.on_share_download = lambda ip, payload: self.got.append(
            ("dl", ip, payload)
        )
        self.service.on_share_open_dir = lambda ip, payload, base=0: self.got.append(
            ("od", ip, payload, base)
        )

    def _feed(self, command, extra: str = "", packet_no: int = 1) -> None:
        data = pkt.build(
            command,
            packet_no=packet_no,
            sender_name="haha",
            sender_host="DESKTOP-SG7APHV",
            extra=extra,
        ).to_bytes("gbk")
        self.service._on_datagram(data, (ALICE, 2425))   # noqa: SLF001

    def test_public_request(self) -> None:
        self._feed(Command.SHARE_PUB_REQ)
        self.assertEqual(self.got[0], ("pub", ALICE))

    def test_list_request(self) -> None:
        self._feed(Command.SHARE_LIST_REQ)
        self.assertEqual(self.got[0], ("list", ALICE, ""))

    def test_list_request_keeps_every_extra_segment(self) -> None:
        """``0x90`` 的附加段要**整串**交给引擎（密码可能在第 2 段）。

        回归：1.6.6 及以前这里只把 ``extra_scalar``（第 1 段）传下去，
        对端把密码放在第 2 段时永远判"密码不符"（用户实测报的就是这个）。
        """
        self._feed(Command.SHARE_LIST_REQ, "\x00secret\x00")
        ip, payload = self.got[0][1], self.got[0][2]
        self.assertEqual(ip, ALICE)
        self.assertIn("secret", payload.split("\x00"))

    def test_password_submission(self) -> None:
        self._feed(Command.SHARE_PWD, "123456")
        ip, pwd, raw = self.got[0][1], self.got[0][2], self.got[0][3]
        self.assertEqual(ip, ALICE)
        self.assertEqual(pwd, "123456")
        # ★ 1.7.5：原始字节也要一起交上去 —— 加扰后的密码可能不是合法 GBK，
        # `pwd` 那条路已经被解码坏了，只有字节能还原明文（§2.86 ⑲）。
        self.assertEqual(raw, b"123456")

    def test_password_submission_hands_over_raw_bytes(self) -> None:
        """原版发来的加扰密码：文本是"MM"，但**字节**才是真凭据。

        线上 ``4d 4d 00``（用户输的是 ``22``）；``extra`` 看着是 "MM"，
        拿它按明文比就是"密码不正确"—— 我们过去正是这么错的。
        """
        data = pkt.build(
            Command.SHARE_PWD, packet_no=9,
            sender_name="haha", sender_host="DESKTOP-SG7APHV", extra="",
        ).to_bytes("gbk") + b"\x4d\x4d\x00"
        self.service._on_datagram(data, (ALICE, 2425))   # noqa: SLF001
        ip, pwd, raw = self.got[0][1], self.got[0][2], self.got[0][3]
        self.assertEqual(ip, ALICE)
        self.assertEqual(raw, b"\x4d\x4d\x00")
        self.assertEqual(fs.unmask_password(raw), "22")

    def test_answer_keeps_the_channel(self) -> None:
        self._feed(Command.SHARE_PUB_ANS, REAL_ENTRY + "\x00")
        self.assertEqual(self.got[0][0], "ans")
        self.assertEqual(self.got[0][1], ALICE)
        self.assertIn("software", self.got[0][2])
        self.assertEqual(self.got[0][3], 0x95)

    def test_error_answer_is_passed_through(self) -> None:
        self._feed(Command.SHARE_LIST_ANS, "Error:Input Password!")
        self.assertEqual(self.got[0][2], "Error:Input Password!")
        self.assertEqual(self.got[0][3], 0x91)

    def test_download_request(self) -> None:
        self._feed(Command.SHARE_DOWNLOAD_REQ, "0_15:57")
        self.assertEqual(self.got[0], ("dl", ALICE, "0_15:57"))

    def test_open_dir_request(self) -> None:
        """``0x96`` 与 ``0x98`` 都要落到 ``on_share_open_dir``，且**带上命令号**。

        命令号必须传下去：应答号跟着它走（0x96→0x95、0x98→0x99）。
        """
        self._feed(Command.SHARE_OPEN_DIR_REQ, "1::15:57::\\subdir")
        self.assertEqual(self.got[0][0], "od")
        self.assertEqual(self.got[0][1], ALICE)
        self.assertIn("subdir", self.got[0][2])
        self.assertEqual(self.got[0][3], int(Command.SHARE_OPEN_DIR_REQ))

    def test_open_dir_request_by_0x98(self) -> None:
        """★ 原版双击共享目录发的是 ``0x98``（§2.136 实测）。

        回归：以前 ``0x98`` 不在分派表里 ⇒ 落进"暂未处理的命令"⇒ 原版等
        应答超时，界面一片空白（用户报的"点进去是空白"）。
        """
        self._feed(Command.SHARE_OPEN_DIR_PUB_REQ, "1::15:57::\\subdir")
        self.assertEqual(self.got[0][0], "od")
        self.assertEqual(self.got[0][1], ALICE)
        self.assertEqual(self.got[0][3], int(Command.SHARE_OPEN_DIR_PUB_REQ))

    def test_dir_listing_answer_by_0x99_is_merged_like_0x95(self) -> None:
        """``0x99`` 是"进目录"的应答，载荷同 ``0x95`` ⇒ 必须走同一条汇聚流程。"""
        self._feed(Command.SHARE_OPEN_DIR_PUB_ANS, REAL_ENTRY + "\x00")
        self.assertEqual(self.got[0][0], "ans")
        self.assertIn("software", self.got[0][2])
        self.assertEqual(self.got[0][3], 0x99)

    def test_unknown_commands_still_do_not_crash(self) -> None:
        """既不是我们的、也不在原版那一组里的命令号：只记日志，不抛异常。

        ★ 这里不能用 ``pkt.build``：它要求传 ``Command`` 枚举（内部要取
        ``.base``），传个裸 int 会 ``AttributeError``。手拼报头才是"真的陌生命令"。
        ★ 别拿 ``0x98`` 当例子 —— 1.9.1 起它是"进共享目录"的正式命令（§2.136）。
        """
        data = b"1:1:haha:HOST:" + str(0xEE).encode() + b":"
        self.service._on_datagram(data, (ALICE, 2425))   # noqa: SLF001
        self.assertEqual(self.got, [])


class TestOutgoingRequests(unittest.TestCase):
    """**发出去**的两条请求（``0x93`` / ``0x96``）载荷必须与原版一致。

    ★ 载荷形状错了对端**一声不吭**（不是回错误，是彻底不理），所以这两条
    只能靠"逐字节比对真机抓到的样本"来钉 —— 样本本身就是实测值：
    ``0_15:57`` 与 ``1::15:57::\\subdir``。
    """

    def setUp(self) -> None:
        self.service = LinxService(port=24252, user_name="我", host_name="测试机")
        self.peer = Peer(ip=ALICE, name="haha")
        self.out: list[bytes] = []
        self.service._send_to = (   # noqa: SLF001
            lambda ip, data, *a, **kw: self.out.append(data)
        )

    def _sent(self) -> pkt.Packet:
        self.assertTrue(self.out, "一个报文都没发出去")
        packet = pkt.Packet.from_bytes(self.out[-1])
        self.assertIsNotNone(packet)
        return packet

    def test_download_payload_is_index_underscore_hhmm(self) -> None:
        self.service.send_share_download(self.peer, 0, "15:57")
        packet = self._sent()
        self.assertEqual(packet.command, int(Command.SHARE_DOWNLOAD_REQ))
        self.assertEqual(packet.extra_scalar, "0_15:57")

    def test_download_without_time_sends_index_only(self) -> None:
        """拿不到修改时间时只发序号 —— 发 ``0_`` 这种半截串原版不认。"""
        self.service.send_share_download(self.peer, 3)
        self.assertEqual(self._sent().extra_scalar, "3")

    def test_open_dir_payload_has_three_segments(self) -> None:
        """命令号用 ``0x98``：那是原版界面自己发的那个（§2.136 实测对照）。"""
        self.service.send_share_open_dir(self.peer, 1, "15:57", "subdir")
        packet = self._sent()
        self.assertEqual(packet.command, int(Command.SHARE_OPEN_DIR_PUB_REQ))
        self.assertEqual(packet.extra_scalar, "1::15:57::\\subdir")

    def test_open_dir_normalises_separators(self) -> None:
        """``a/b`` 与 ``\\a\\b`` 都要发出原版那种**单前导反斜杠**的写法。"""
        self.service.send_share_open_dir(self.peer, 2, "08:05", "/a/b")
        self.assertEqual(self._sent().extra_scalar, "2::08:05::\\a\\b")

    def test_answer_command_can_be_forced(self) -> None:
        """``command=`` 一给就必须用那个号 —— 进目录的应答靠它（§2.136）。

        ``0x96`` 用 ``0x95`` 回、``0x98`` 用 ``0x99`` 回，**回复跟请求配对**；
        回错号对端不是报错，是彻底不理（界面一片空白）。
        """
        self.service.send_share_answer(
            self.peer, "0::a.txt::1::3::2026-01-01 00:00::0", command=0x99
        )
        packet = self._sent()
        self.assertEqual(packet.command, 0x99)
        self.assertEqual(packet.extra_scalar, "0::a.txt::1::3::2026-01-01 00:00::0")

    def test_answer_defaults_to_the_public_list_command(self) -> None:
        self.service.send_share_answer(self.peer, "0::a.txt::1::3::2026-01-01 00:00::0")
        self.assertEqual(self._sent().command, int(Command.SHARE_PUB_ANS))

    def test_offline_peer_sends_nothing(self) -> None:
        self.service.send_share_download(None, 0, "15:57")
        self.service.send_share_open_dir(None, 0, "15:57", "subdir")
        self.assertEqual(self.out, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
