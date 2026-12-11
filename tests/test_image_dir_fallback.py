"""§2.146 回归：**下载目录能建/存在，但写不进去**时，图片仍要能显示。

用户报障原文：「原版向复刻版多人发送图片时，能收到消息，但图片不显示」。

日志铁证（``dist_v150/LinX/linx.log``，2026-11-19）::

    22:12:24  172.18.240.227 的内嵌图片已收齐（48 字节，传输号 e75006c9）
    22:12:24  保存内嵌图片失败：[WinError 5] 拒绝访问。: 'C:/Users/<旧用户名>/Desktop\\images'

图片**收全了**，字节一个不差，卡在落盘。原因不在"多人发送"（单人发也一样）：
``settings.json`` 里的 ``download_dir`` 还是重装系统前那个用户的桌面。
那个目录**还在**、``os.path.isdir`` 为真、``os.access(W_OK)`` 也为真
（Windows 上它只看只读属性，不看 ACL），但真往里写就是"拒绝访问"。

于是 ``_ensure_download_dir`` 里那句"是目录就直接放行"把死路径当成了活路径，
一路拖到收图时 ``open(path, 'wb')`` 才炸 —— 界面上什么都不出，看起来跟没收到一样。

这里钉住三件事：

1. 判定必须**真写一次**（存在 ≠ 能写）；
2. 图片目录写不进去要**退到临时目录**，宁可存临时位置也不能丢图；
3. 连 ``save_image_ex`` 都失败时，引擎要换地方重试，不许直接丢弃。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.core.engine import EngineCallbacks, LinxEngine  # noqa: E402
from linx.protocol import inline_image  # noqa: E402
from linx.store import config as cfg  # noqa: E402
from linx.store.config import RECV_DIR_NAME, Settings  # noqa: E402
from linx.store.history import History  # noqa: E402

#: 够 ``guess_mime`` 认出 PNG 就行（落盘时后缀按 magic 判，不看名字）
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + bytes(range(64))


class TestImageWriteDir(unittest.TestCase):
    """``image_write_dir()`` 是收图/截图落盘的唯一入口。"""

    def setUp(self) -> None:
        cfg._reset_home_cache()  # noqa: SLF001 - 缓存跨用例会串味
        self.addCleanup(cfg._reset_home_cache)  # noqa: SLF001
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)

    def test_writable_download_dir_uses_its_images_subfolder(self) -> None:
        """正常情况还是 ``<下载目录>/images``，不许退化成临时目录。"""
        expected = os.path.join(self.tmp.name, "images")
        self.assertEqual(cfg.image_write_dir(self.tmp.name), expected)
        self.assertTrue(os.path.isdir(expected), "目录要真的建出来")

    def test_existing_but_unwritable_dir_falls_back_to_temp(self) -> None:
        """目录存在但写不进去 → 退到临时目录（不是直接失败）。

        这里用打桩模拟"能建目录、不能写文件"：Windows 上造一个这样的真目录
        要靠 ACL，跑测试的环境没那个权限。
        """
        dead = os.path.join(self.tmp.name, "old-user-desktop")
        os.makedirs(dead, exist_ok=True)  # 前提：目录**存在**
        with mock.patch.object(cfg, "_is_writable", lambda p: False):
            got = cfg.image_write_dir(dead)
        self.assertNotEqual(
            got, os.path.join(dead, "images"), "不可写目录不许当图片目录用"
        )
        self.assertTrue(
            os.path.isdir(got), f"兜底目录必须真的存在，实际 {got}"
        )
        self.assertIn("linx-images", got)

    @unittest.skipUnless(sys.platform == "win32",
                         "UNC 路径（\\\\nas\\share）与大小写不敏感是 Windows 语义，Linux 上不成立")
    def test_network_path_is_used_as_is(self) -> None:
        """网络路径不探测也不兜底（探测没挂上的 SMB 会卡十几秒）。

        断言用 ``os.path.join`` 拼期望值：Windows 上拼出来是反斜杠，
        写死 ``//nas/share/images`` 会假失败。
        """
        self.assertEqual(cfg.image_write_dir(r"\\nas\share"), r"\\nas\share\images")
        self.assertEqual(
            cfg.image_write_dir("//nas/share"), os.path.join("//nas/share", "images")
        )


class TestEnsureDownloadDir(unittest.TestCase):
    """``_ensure_download_dir()`` 决定本次运行到底往哪儿存。"""

    def setUp(self) -> None:
        cfg._reset_home_cache()  # noqa: SLF001
        self.addCleanup(cfg._reset_home_cache)  # noqa: SLF001
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)

    def test_default_dir_is_under_data_dir_and_unbranded(self) -> None:
        """§2.147：默认接收目录 = **数据目录**下 ``接收文件``，名字不许带旧品牌。

        数据目录就是 ``settings.json`` / ``linx.db`` 所在的那个 —— 绿色版打包后
        正是**可执行文件所在目录**，所以收到的东西跟程序数据放一起。
        """
        default = cfg._default_download_dir()  # noqa: SLF001
        self.assertEqual(os.path.dirname(default), cfg.data_dir())
        self.assertEqual(os.path.basename(default), RECV_DIR_NAME)
        for word in ("飞秋", "feiq", "FeiQ"):
            self.assertNotIn(word, default, f"目录名里还在用旧品牌：{default}")

    def test_legacy_default_is_migrated(self) -> None:
        """旧默认目录（``~/Downloads/飞秋接收文件``）按值迁到新位置。"""
        legacy = os.path.join(os.path.expanduser("~"), "Downloads", "飞秋接收文件")
        inst = Settings()
        inst.download_dir = legacy
        cfg._ensure_download_dir(inst)
        self.assertNotEqual(inst.download_dir, legacy, "旧默认目录必须迁走")
        self.assertEqual(inst.download_dir, cfg._default_download_dir())  # noqa: SLF001
        self.assertEqual(
            getattr(inst, "_download_dir_moved_from", ""),
            legacy,
            "迁移要留痕 —— 启动日志要靠它说'已迁到'",
        )
        self.assertEqual(
            getattr(inst, "_download_dir_reset_from", ""),
            "",
            "迁移不是'不可用'，别混成同一句文案",
        )

    @unittest.skipUnless(sys.platform == "win32",
                         "UNC 路径（\\\\nas\\share）与大小写不敏感是 Windows 语义，Linux 上不成立")
    def test_legacy_match_ignores_slash_style_and_case(self) -> None:
        """斜杠方向、大小写不同也要认成旧默认值（Windows 上两种写法都合法）。"""
        legacy = os.path.join(os.path.expanduser("~"), "Downloads", "飞秋接收文件")
        self.assertTrue(cfg._is_legacy_download_dir(legacy.replace("\\", "/")))  # noqa: SLF001
        self.assertTrue(cfg._is_legacy_download_dir(legacy.upper()))  # noqa: SLF001
        self.assertFalse(cfg._is_legacy_download_dir(self.tmp.name))  # noqa: SLF001

    def test_unwritable_data_dir_falls_back_to_downloads(self) -> None:
        """数据目录写不进去（装在 Program Files）→ 退 ``~/Downloads/接收文件``。"""

        def only_fallback_writable(path: str) -> bool:
            return cfg._norm_path(path) == cfg._norm_path(  # noqa: SLF001
                cfg._fallback_download_dir()  # noqa: SLF001
            )

        with mock.patch.object(cfg, "_is_writable", only_fallback_writable):
            picked = cfg._pick_default_download_dir()  # noqa: SLF001
        self.assertEqual(picked, cfg._fallback_download_dir())  # noqa: SLF001
        self.assertNotIn("飞秋", picked)

    def test_existing_but_unwritable_dir_is_replaced(self) -> None:
        """★ 本轮核心：``isdir`` 为真的死路径必须被换掉。

        改之前这里写的是 ``if os.path.isdir(target): return`` —— 用户那台机器
        上这条分支直接放行，收图才炸。
        """
        dead = os.path.join(self.tmp.name, "Desktop")
        os.makedirs(dead, exist_ok=True)
        inst = Settings()
        inst.download_dir = dead
        with mock.patch.object(cfg, "_is_writable", lambda p: False):
            cfg._ensure_download_dir(inst)
        self.assertNotEqual(inst.download_dir, dead)
        self.assertEqual(
            inst.download_dir, cfg._default_download_dir(),  # noqa: SLF001
            "换掉之后要落到默认接收目录",
        )
        self.assertEqual(
            getattr(inst, "_download_dir_reset_from", ""),
            dead,
            "原值要记下来 —— 启动时那句'下载目录 X 不可用，本次改用 Y'靠它",
        )

    def test_writable_dir_is_left_alone(self) -> None:
        """能写的目录不许被动。"""
        inst = Settings()
        inst.download_dir = self.tmp.name
        cfg._ensure_download_dir(inst)
        self.assertEqual(inst.download_dir, self.tmp.name)
        self.assertEqual(getattr(inst, "_download_dir_reset_from", ""), "")


class TestInlineImageSaveDegrade(unittest.TestCase):
    """落盘失败 ≠ 图看不见：引擎要换地方重试。"""

    def setUp(self) -> None:
        cfg._reset_home_cache()  # noqa: SLF001
        self.addCleanup(cfg._reset_home_cache)  # noqa: SLF001
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.logs: list[str] = []
        self.messages: list = []
        self.history = History(os.path.join(self.tmp.name, "linx.db"))
        self.addCleanup(self.history.close)
        settings = Settings()
        settings.download_dir = self.tmp.name
        self.engine = LinxEngine(
            settings,
            history=self.history,
            host_name="host-bob",
            callbacks=EngineCallbacks(
                log=self.logs.append, message=self.messages.append
            ),
        )
        self.addCleanup(self.engine.stop)

    def test_image_dir_is_images_subfolder_of_download_dir(self) -> None:
        self.assertEqual(
            self.engine._image_dir(),  # noqa: SLF001
            os.path.join(self.tmp.name, "images"),
        )

    def test_save_failure_retries_in_temp_dir(self) -> None:
        """第一次写失败 → 换临时目录重试，图要照样挂到消息上。"""
        real = inline_image.save_image_ex
        tried: list[str] = []

        def flaky(data, directory, name_hint=""):
            tried.append(directory)
            if len(tried) == 1:
                raise OSError(13, "Permission denied", directory)
            return real(data, directory, name_hint)

        with mock.patch.object(inline_image, "save_image_ex", flaky):
            self.engine._on_inline_image_data(  # noqa: SLF001
                "172.18.240.227", PNG_BYTES, "e75006c9"
            )

        self.assertEqual(len(tried), 2, "失败后必须再试一次，不能直接放弃")
        self.assertEqual(len(self.messages), 1, "图要挂成一条 IMAGE 消息")
        msg = self.messages[0]
        att = msg.attachments[0]
        self.assertTrue(os.path.exists(att.local_path), "落盘的图必须真的在")
        self.assertNotEqual(
            os.path.dirname(att.local_path),
            tried[0],
            "第二次要换目录，不许原地重试",
        )
        with open(att.local_path, "rb") as fh:
            self.assertEqual(fh.read(), PNG_BYTES, "兜底路径上的字节不许变")
        self.assertTrue(
            any("改存临时目录重试" in line for line in self.logs),
            f"降级必须留痕，实际日志：{self.logs}",
        )

    def test_both_attempts_failing_only_logs(self) -> None:
        """两边都写不进去：只记日志，不许抛出去打断整包处理。"""

        def always_fail(data, directory, name_hint=""):
            raise OSError(13, "Permission denied", directory)

        with mock.patch.object(inline_image, "save_image_ex", always_fail):
            self.engine._on_inline_image_data(  # noqa: SLF001
                "172.18.240.227", PNG_BYTES, "e75006c9"
            )
        self.assertEqual(self.messages, [], "存不下来就不该凭空造一条空消息")
        self.assertTrue(
            any("仍无法保存" in line for line in self.logs),
            f"两次都失败要说清楚，实际日志：{self.logs}",
        )


    def test_old_chinese_recv_dir_is_renamed_in_place(self) -> None:
        """★★ 1.9.98：旧的中文收件目录原地改成 ``Received Files``，文件不丢。

        用户 2026-12-10 要求收件目录改英文名；老用户目录里可能已经躺着
        收过的文件，所以只能 rename，绝不能"新建一个空目录换个名字"。
        """
        import tempfile

        from linx.store import config as cfg

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            old = os.path.join(tmp, "接收文件")
            os.makedirs(old)
            leftover = os.path.join(old, "a.txt")
            with open(leftover, "w", encoding="utf-8") as fh:
                fh.write("x")

            inst = cfg.Settings()
            inst.download_dir = old
            cfg._ensure_download_dir(inst)  # noqa: SLF001

            self.assertEqual(os.path.basename(inst.download_dir), cfg.RECV_DIR_NAME)
            self.assertTrue(os.path.exists(os.path.join(inst.download_dir, "a.txt")),
                            "旧目录里的文件必须跟着走")
            self.assertFalse(os.path.exists(old), "旧目录不该还留着")


    def test_recv_dir_from_old_install_follows_current_program(self) -> None:
        """★★ 1.9.99：``settings.json`` 里记着**旧安装目录**的默认收件路径时，
        必须重新指到当前程序旁 —— 用户报障"接收目录没跟着程序走"。

        判定依据：目录名是 ``Received Files``（或旧的 ``接收文件``），且旁边就是
        程序本体（``LinX.exe`` / ``_internal``）。整块文件夹拷走后旧路径失效/错位，
        只有这种情况才自动跟随。
        """
        import tempfile

        from linx.store import config as cfg

        old_install = tempfile.mkdtemp(prefix="linx_old_")
        self.addCleanup(lambda: __import__("shutil").rmtree(old_install, ignore_errors=True))
        os.makedirs(os.path.join(old_install, "data", "Received Files"))
        with open(os.path.join(old_install, "LinX.exe"), "w", encoding="utf-8") as fh:
            fh.write("x")

        inst = cfg.Settings()
        inst.download_dir = os.path.join(old_install, "data", "Received Files")
        cfg._ensure_download_dir(inst)  # noqa: SLF001

        self.assertEqual(inst.download_dir, cfg._pick_default_download_dir())  # noqa: SLF001

    def test_custom_recv_dir_is_not_rewritten(self) -> None:
        """用户自己挑的目录（哪怕就叫 Received Files）必须原样保留。"""
        import tempfile

        from linx.store import config as cfg

        custom = tempfile.mkdtemp(prefix="linx_custom_")
        self.addCleanup(lambda: __import__("shutil").rmtree(custom, ignore_errors=True))
        mine = os.path.join(custom, "Received Files")
        os.makedirs(mine)

        inst = cfg.Settings()
        inst.download_dir = mine
        cfg._ensure_download_dir(inst)  # noqa: SLF001
        self.assertEqual(inst.download_dir, mine)


if __name__ == "__main__":
    unittest.main()
