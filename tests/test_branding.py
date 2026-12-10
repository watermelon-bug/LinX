"""§2.147 品牌清理：界面上不许再出现旧产品名，收到的文件也不许放在旧品牌目录里。

用户原话：`不要放这里，和其他文件一样，放到执行文件所在目录，而且前面也说了
产品名字改了，不要再出现feiq或者飞秋之类的字样`。

两件事一起钉住：

1. **默认接收目录** = 数据目录（绿色版 = exe 所在目录）下的 ``接收文件``，
   且目录名不带旧品牌；
2. **界面字符串**里没有 ``飞秋`` / ``feiq``。

第 2 条用 AST 扫 ``linx/ui/*.py`` 的**字符串常量**：

* 跳过 docstring / 属性文档（``ast.Expr`` 里孤立的字符串）—— 那些是注释性质的，
  里面写满"原版飞秋怎么怎么样"的取证结论，属于**证据**，不该被清理；
* 跳过 CSS 注释块 ``/* ... */`` —— QSS 里那些注释不会显示在界面上。

这样剩下的就是真正会被画到屏幕上的文字。
"""

from __future__ import annotations

import ast
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.store import config as cfg  # noqa: E402

UI_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "linx", "ui")

#: 旧品牌（大小写都算）
LEGACY_WORDS = ("飞秋", "feiq")

#: 允许出现的**文件名/目录名**（不是给人看的文案，与对端/旧版本互通要用原字）。
_LEGACY_FILE_NAMES = {
    "FeiQ-Py",      # 改名前的程序目录（找上一版数据要看它）
    "feiq.db",      # 旧聊天记录库（自动搬过来）
    "feiq.ini",     # 原版配置文件（要认它）
    "feiq.exe",     # 原版进程（互通用）
    "FeiqCfg.xml",  # 原版配置
}

_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)


def _visible_strings(path: str):
    """产出 ``(行号, 文本)`` —— 只含**会参与渲染**的字符串常量。"""
    with open(path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    # 孤立的字符串表达式 = docstring / 属性文档，跳过
    prose = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        if id(node) in prose:
            continue
        yield node.lineno, _CSS_COMMENT.sub("", node.value)


class TestReceiveDir(unittest.TestCase):
    def setUp(self) -> None:
        cfg._reset_home_cache()  # noqa: SLF001
        self.addCleanup(cfg._reset_home_cache)  # noqa: SLF001

    def test_default_receive_dir_lives_with_the_program(self) -> None:
        """默认接收目录 = 数据目录下 ``接收文件``（绿色版 = exe 边上）。"""
        default = cfg._default_download_dir()  # noqa: SLF001
        self.assertEqual(
            os.path.dirname(default),
            cfg.data_dir(),
            "接收目录必须跟 settings.json / linx.db 在同一个目录",
        )
        self.assertEqual(os.path.basename(default), cfg.RECV_DIR_NAME)

    def test_default_receive_dir_is_not_the_downloads_folder(self) -> None:
        """不许再往用户「下载」文件夹里塞（用户明确要求）。"""
        default = cfg._default_download_dir()  # noqa: SLF001
        self.assertNotEqual(
            os.path.dirname(default),
            os.path.join(os.path.expanduser("~"), "Downloads"),
            "接收目录不该落在 ~/Downloads 下",
        )

    def test_default_receive_dir_has_no_legacy_brand(self) -> None:
        default = cfg._default_download_dir()  # noqa: SLF001
        for word in LEGACY_WORDS:
            self.assertNotIn(word, default.lower())
        self.assertNotIn("飞秋", cfg._fallback_download_dir())  # noqa: SLF001


class TestUiStrings(unittest.TestCase):
    def test_ui_strings_carry_no_legacy_brand(self) -> None:
        """★ 界面字符串里不许出现旧产品名（用户明确要求）。"""
        offenders: list[str] = []
        for name in sorted(os.listdir(UI_DIR)):
            if not name.endswith(".py"):
                continue
            path = os.path.join(UI_DIR, name)
            for lineno, text in _visible_strings(path):
                low = text.lower()
                for word in LEGACY_WORDS:
                    if word in low:
                        snippet = text.strip().replace("\n", " ")[:60]
                        offenders.append(f"linx/ui/{name}:{lineno}: {snippet!r}")
                        break
        self.assertEqual(offenders, [], "这些可见文案里还有旧品牌：\n" + "\n".join(offenders))

    def test_packaging_and_cli_texts_carry_no_legacy_brand(self) -> None:
        """★ §2.185：exe 元数据 / ``--help`` 也是**用户看得见**的文案。

        2026-11-22 用户截图：Windows 通知气泡的标题行写着「邻讯 LinX —— 兼容
        飞秋/IPMSG 协议的局…」。界面里早清干净了，漏的是
        ``packaging/build.py`` 的 ``APP_DESCRIPTION``（写进 exe 的
        VersionInfo/FileDescription，通知气泡拿它当应用名）和 ``main.py`` 的
        argparse 描述。
        """
        root = os.path.dirname(os.path.dirname(UI_DIR))    # .../LinX
        watched = [
            os.path.join(root, "packaging", "build.py"),
            os.path.join(root, "main.py"),
        ]
        offenders: list[str] = []
        for path in watched:
            label = os.path.relpath(path, root).replace(os.sep, "/")
            for lineno, text in _visible_strings(path):
                stripped = text.strip()
                # ★ 这几个是**文件名**不是文案：原版互通 / 旧目录名，一个字母都
                #   不许改（`FeiQ-Py` 是改名前的目录、`feiq.db` 是要搬过来的旧库）。
                if stripped in _LEGACY_FILE_NAMES:
                    continue
                low = text.lower()
                if any(word in low for word in LEGACY_WORDS):
                    snippet = text.strip().replace("\n", " ")[:60]
                    offenders.append(f"{label}:{lineno}: {snippet!r}")
        self.assertEqual(offenders, [], "打包/命令行文案里还有旧品牌：\n" + "\n".join(offenders))


class TestNoDuplicateMethods(unittest.TestCase):
    """★★ §2.153：同一个类里**不许出现两个同名方法** —— 后一个会静默盖掉前一个。

    真实事故（2026-11-21）：给 ``GroupChatWindow`` 加"截图时隐藏群聊窗"时，
    新的 ``_pick_screenshot`` 插到了旧的上面 ⇒ 生效的是旧的 2 参数版本，
    藏的是主窗，用户看到的是「选了隐藏窗口，群聊窗口还是没藏」。

    Python 不报错、静态检查也不叫，唯一的症状是"明明改了没生效"。
    所以拿 AST 扫一遍：**只要同一个 class 体内有两个同名 def 就红**。
    """

    def test_no_class_defines_the_same_method_twice(self) -> None:
        root = os.path.dirname(UI_DIR)
        offenders: list[str] = []
        for base, _dirs, files in os.walk(root):
            if "__pycache__" in base:
                continue
            for name in sorted(files):
                if not name.endswith(".py"):
                    continue
                path = os.path.join(base, name)
                with open(path, encoding="utf-8") as handle:
                    tree = ast.parse(handle.read(), filename=path)
                for node in ast.walk(tree):
                    if not isinstance(node, ast.ClassDef):
                        continue
                    seen: dict[str, list[int]] = {}
                    for item in node.body:
                        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            seen.setdefault(item.name, []).append(item.lineno)
                    for meth, lines in seen.items():
                        if len(lines) > 1:
                            rel = os.path.relpath(path, root)
                            offenders.append(f"{rel}:{node.name}.{meth} 重复定义于行 {lines}")
        self.assertEqual(
            offenders, [],
            "同名方法定义了两遍（后者会静默盖掉前者）：\n" + "\n".join(offenders),
        )


if __name__ == "__main__":
    unittest.main()
