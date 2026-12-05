"""命令行接口测试（原版 ``feiq.exe msg:*.xml`` / ``userxml:*.xml``）。

这里最要紧的两条是**安全线**，都写成了可判定的行为：

* 收件人解析不出来（含**重名命中多人**）⇒ 整批一条都不发；
* 附件路径不存在 ⇒ 直接失败，不"发一半"。

用一个假的 app（只记调用）来跑，不需要真的起网络。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ElementTree

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx import cli  # noqa: E402
from linx.model.peer import Peer  # noqa: E402


class FakeApp:
    """只记账的假应用 —— 命令行接口只依赖这几个方法。"""

    def __init__(self, peers: list[Peer]) -> None:
        self._peers = peers
        self.texts: list[tuple[str, str]] = []
        self.files: list[tuple[str, tuple[str, ...], str]] = []
        self.images: list[tuple[str, str]] = []

    def grouped_peers(self, *args, **kwargs):
        return [(None, list(self._peers))]

    def send_text(self, ip: str, text: str) -> None:
        self.texts.append((ip, text))

    def send_files(self, ip: str, paths, text: str = "") -> None:
        self.files.append((ip, tuple(paths), text))

    def send_image(self, ip: str, path: str) -> None:
        self.images.append((ip, path))


class TestCliParsing(unittest.TestCase):
    def test_recognise_msg_and_userxml(self) -> None:
        self.assertEqual(cli.parse_argv(["msg:a.xml"]).kind, "msg")
        self.assertEqual(cli.parse_argv(["msg:a.xml"]).path, "a.xml")
        self.assertEqual(cli.parse_argv(["userxml:out.xml"]).kind, "userxml")
        # 大小写不敏感：Windows 上脚本里写 Msg: 也得认
        self.assertEqual(cli.parse_argv(["MSG:A.XML"]).kind, "msg")

    def test_no_command_is_none(self) -> None:
        self.assertIsNone(cli.parse_argv(["--headless"]))
        self.assertIsNone(cli.parse_argv([]))

    def test_newzone_is_explicitly_rejected(self) -> None:
        """不做的功能要**明说**，不能装作没看见、也不能静静退出 0。"""
        with self.assertRaises(cli.CliError) as ctx:
            cli.parse_argv(["newzone:n.html"])
        self.assertIn("不支持", str(ctx.exception))

    def test_is_command_token(self) -> None:
        self.assertTrue(cli.is_command_token("msg:x.xml"))
        self.assertFalse(cli.is_command_token("--port"))

    def test_wait_port_option_is_accepted(self) -> None:
        """1.9.80：重启时新进程带 --wait-port，argparse 必须先认得它。"""
        from main import build_parser

        args = build_parser().parse_args(["--port", "2425", "--wait-port", "7.5"])
        self.assertEqual(args.port, 2425)
        self.assertEqual(args.wait_port, 7.5)


class TestCliXml(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = self._tmp.name

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, name: str, body: str) -> str:
        path = os.path.join(self.root, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(body)
        return path

    def test_read_messages(self) -> None:
        path = self._write(
            "m.xml",
            """<linx>
                 <msg to="192.168.1.5" text="你好"/>
                 <msg to="张三" text="报表" file="D:/a.xlsx;D:/b.xlsx"/>
                 <msg to="192.168.1.6" image="C:/s/1.png"/>
               </linx>""",
        )
        items = cli.read_messages(path)
        self.assertEqual([m.to for m in items], ["192.168.1.5", "张三", "192.168.1.6"])
        self.assertEqual(items[1].files, ("D:/a.xlsx", "D:/b.xlsx"))
        self.assertEqual(items[2].images, ("C:/s/1.png",))
        self.assertEqual(items[0].text, "你好")

    def test_entries_without_to_are_skipped(self) -> None:
        """没有收件人的条目丢掉 —— 猜一个收件人的代价比不发大得多。"""
        path = self._write(
            "m.xml", '<linx><msg text="发给谁呢"/><msg to="1.2.3.4" text="hi"/></linx>'
        )
        items = cli.read_messages(path)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].to, "1.2.3.4")

    def test_empty_or_broken_xml_is_an_error(self) -> None:
        with self.assertRaises(cli.CliError):
            cli.read_messages(os.path.join(self.root, "不存在.xml"))
        with self.assertRaises(cli.CliError):
            cli.read_messages(self._write("bad.xml", "<linx><msg"))
        with self.assertRaises(cli.CliError):
            cli.read_messages(self._write("none.xml", "<linx></linx>"))
        with self.assertRaises(cli.CliError):
            cli.read_messages("")

    def test_write_peers_roundtrip(self) -> None:
        peers = [
            Peer(ip="192.168.1.5", name="张三", host="PC-1", group="项目组", signature="在忙"),
            Peer(ip="192.168.1.6", name="李四", host="PC-2"),
        ]
        target = os.path.join(self.root, "out", "friends.xml")
        self.assertEqual(cli.write_peers(target, peers, version="9.9"), 2)
        root = ElementTree.parse(target).getroot()
        self.assertEqual(root.tag, "linx")
        self.assertEqual(root.get("version"), "9.9")
        nodes = root.findall("peer")
        self.assertEqual(len(nodes), 2)
        self.assertEqual(nodes[0].get("name"), "张三")
        self.assertEqual(nodes[0].get("ip"), "192.168.1.5")
        self.assertEqual(nodes[0].get("group"), "项目组")

    def test_write_peers_requires_path(self) -> None:
        with self.assertRaises(cli.CliError):
            cli.write_peers("", [])


class TestResolvePeer(unittest.TestCase):
    def setUp(self) -> None:
        self.peers = [
            Peer(ip="192.168.1.5", name="张三", host="PC-1"),
            Peer(ip="192.168.1.6", name="李四", host="PC-2"),
            Peer(ip="192.168.1.7", name="张三", host="PC-3"),  # 重名
        ]

    def test_ip_passes_through(self) -> None:
        self.assertEqual(cli.resolve_peer("192.168.1.5", self.peers), "192.168.1.5")

    def test_unique_name_and_host(self) -> None:
        self.assertEqual(cli.resolve_peer("李四", self.peers), "192.168.1.6")
        self.assertEqual(cli.resolve_peer("PC-1", self.peers), "192.168.1.5")
        self.assertEqual(cli.resolve_peer("pc-2", self.peers), "192.168.1.6")

    def test_duplicate_name_refuses(self) -> None:
        """两个"张三" ⇒ 宁可不发。把报表发给同名的人比没发出去严重。"""
        self.assertIsNone(cli.resolve_peer("张三", self.peers))

    def test_unknown_name(self) -> None:
        self.assertIsNone(cli.resolve_peer("王五", self.peers))
        self.assertIsNone(cli.resolve_peer("", self.peers))


class TestCliExecute(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = self._tmp.name
        self.peers = [
            Peer(ip="192.168.1.5", name="张三", host="PC-1"),
            Peer(ip="192.168.1.6", name="李四", host="PC-2"),
        ]
        self.app = FakeApp(self.peers)
        self.logs: list[str] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _xml(self, body: str) -> str:
        path = os.path.join(self.root, "mail.xml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(f"<linx>{body}</linx>")
        return path

    def _file(self, name: str = "报表.xlsx") -> str:
        path = os.path.join(self.root, name)
        with open(path, "wb") as fh:
            fh.write(b"x")
        return path

    def _run(self, body: str, **kwargs) -> int:
        return cli.execute(
            self.app,
            cli.CliCommand(kind="msg", path=self._xml(body)),
            sleep=lambda _s: None,
            linger=0,
            timeout=0,
            logger=self.logs.append,
            **kwargs,
        )

    # -- 发送 ----------------------------------------------------------

    def test_send_text_by_ip_and_name(self) -> None:
        code = self._run(
            '<msg to="192.168.1.5" text="你好"/><msg to="李四" text="在吗"/>'
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            self.app.texts, [("192.168.1.5", "你好"), ("192.168.1.6", "在吗")]
        )

    def test_send_files_with_text(self) -> None:
        target = self._file()
        code = self._run(f'<msg to="192.168.1.5" text="看这个" file="{target}"/>')
        self.assertEqual(code, 0)
        self.assertEqual(self.app.files, [("192.168.1.5", (target,), "看这个")])
        self.assertEqual(self.app.texts, [])  # 附件跟文本一起走，不另外发一条

    def test_send_image_is_inline(self) -> None:
        """图片走内嵌图片（对方在聊天框里直接看到图），不是文件。"""
        shot = self._file("1.png")
        code = self._run(f'<msg to="192.168.1.5" image="{shot}"/>')
        self.assertEqual(code, 0)
        self.assertEqual(self.app.images, [("192.168.1.5", shot)])
        self.assertEqual(self.app.files, [])

    # -- 两条安全线 ----------------------------------------------------

    def test_unknown_recipient_sends_nothing(self) -> None:
        """**整批不发** —— 不能出现"发了三个人才发现第四个名字写错了"。"""
        good = self._file()
        code = self._run(
            f'<msg to="192.168.1.5" text="hi"/>'
            f'<msg to="查无此人" file="{good}"/>'
        )
        self.assertEqual(code, 2)
        self.assertEqual(self.app.texts, [])
        self.assertEqual(self.app.files, [])
        self.assertTrue(any("整批未发送" in line for line in self.logs))

    def test_duplicate_name_sends_nothing(self) -> None:
        self.app = FakeApp(self.peers + [Peer(ip="192.168.1.7", name="张三")])
        code = self._run('<msg to="张三" text="hi"/>')
        self.assertEqual(code, 2)
        self.assertEqual(self.app.texts, [])

    def test_missing_attachment_fails_before_anything_is_sent(self) -> None:
        code = self._run(
            '<msg to="192.168.1.5" text="hi"/>'
            '<msg to="192.168.1.6" file="D:/不存在的报表.xlsx"/>'
        )
        self.assertEqual(code, 2)
        self.assertEqual(self.app.texts, [])
        self.assertTrue(any("找不到附件" in line for line in self.logs))

    def test_message_without_anything_is_rejected(self) -> None:
        code = self._run('<msg to="192.168.1.5"/>')
        self.assertEqual(code, 2)
        self.assertEqual(self.app.texts, [])

    # -- 导出好友列表 --------------------------------------------------

    def test_userxml_exports_current_peers(self) -> None:
        target = os.path.join(self.root, "friends.xml")
        code = cli.execute(
            self.app,
            cli.CliCommand(kind="userxml", path=target),
            version="1.2.3",
            linger=0,
            logger=self.logs.append,
        )
        self.assertEqual(code, 0)
        root = ElementTree.parse(target).getroot()
        self.assertEqual(len(root.findall("peer")), 2)
        self.assertEqual(root.get("version"), "1.2.3")

    def test_userxml_with_no_peers_still_writes_a_file(self) -> None:
        """一个邻居都没有也是**成功**（导出一份空列表），不是错误。"""
        target = os.path.join(self.root, "empty.xml")
        code = cli.execute(
            FakeApp([]),
            cli.CliCommand(kind="userxml", path=target),
            linger=0,
            timeout=0,  # 不等邻居 —— 否则这里要真的空转 10 秒
        )
        self.assertEqual(code, 0)
        self.assertTrue(os.path.isfile(target))

    def test_userxml_waits_for_peers_to_show_up(self) -> None:
        """刚启动时在线列表是空的，**必须等一会儿**再导 —— 否则导出的是一张空表。"""
        app = FakeApp([])

        def _sleep(_seconds: float) -> None:
            app._peers = [Peer(ip="192.168.1.5", name="张三")]  # noqa: SLF001

        target = os.path.join(self.root, "waited.xml")
        code = cli.execute(
            app,
            cli.CliCommand(kind="userxml", path=target),
            linger=0,
            timeout=5.0,
            sleep=_sleep,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(ElementTree.parse(target).getroot().findall("peer")), 1)

    # -- 等待邻居上线 --------------------------------------------------

    def test_target_coming_online_later_is_waited_for(self) -> None:
        app = FakeApp([])

        def _sleep(_seconds: float) -> None:
            app._peers = [Peer(ip="192.168.1.5", name="张三")]  # noqa: SLF001

        code = cli.execute(
            app,
            cli.CliCommand(kind="msg", path=self._xml('<msg to="张三" text="hi"/>')),
            sleep=_sleep,
            timeout=5.0,
            linger=0,
        )
        self.assertEqual(code, 0)
        self.assertEqual(app.texts, [("192.168.1.5", "hi")])


if __name__ == "__main__":
    unittest.main(verbosity=2)
