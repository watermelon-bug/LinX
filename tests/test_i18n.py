# -*- coding: utf-8 -*-
"""本地化基础设施（README.dev §2.232）。

钉三件事：

1. **中文模式必须恒等** —— 1400 条用例都断言中文文案，`tr()` 在 zh 下必须原样返回；
2. **缺 key 回退原文** —— 没翻的句子不能变成空白；
3. **词典不许有死 key** —— `en.json` 里的每个 key 都得在源码里真的被 `tr("…")` 用过，
   否则改一句文案就会悄悄留下一条永远用不到的译文。

跑法::

    python -m unittest tests.test_i18n -q
"""

from __future__ import annotations

import ast
import glob
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.i18n import (  # noqa: E402
    LANGUAGES,
    available_languages,
    current_language,
    on_change,
    set_language,
    tr,
)


class TestTranslate(unittest.TestCase):
    def tearDown(self) -> None:
        set_language("zh", notify=False)

    def test_chinese_is_identity(self) -> None:
        set_language("zh", notify=False)
        for text in ("发送", "群成员", "", "没翻的句子"):
            self.assertEqual(tr(text), text, "中文模式下 tr() 必须原样返回")

    def test_english_uses_table(self) -> None:
        # 不写死某条（词典会随抽取进度增删），直接拿表里第一条来对
        set_language("en", notify=False)
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        table = json.load(
            open(os.path.join(here, "linx", "i18n", "en.json"), encoding="utf-8")
        )
        key = next(k for k in table if not k.startswith("_"))
        self.assertEqual(tr(key), table[key])

    def test_missing_key_falls_back(self) -> None:
        set_language("en", notify=False)
        self.assertEqual(tr("这句一定没翻"), "这句一定没翻", "缺 key 要回退原文")

    def test_unknown_language_falls_back_to_chinese(self) -> None:
        self.assertEqual(set_language("klingon", notify=False), "zh")
        self.assertEqual(current_language(), "zh")

    def test_language_list(self) -> None:
        langs = dict(available_languages())
        self.assertIn("zh", langs)
        self.assertIn("en", langs)
        self.assertEqual(langs["zh"], LANGUAGES["zh"])

    def test_on_change_fires(self) -> None:
        seen: list[str] = []
        on_change(seen.append)
        set_language("en")
        set_language("zh")
        self.assertIn("en", seen)
        self.assertIn("zh", seen)


class TestDictionaryHygiene(unittest.TestCase):
    def test_every_key_is_used_in_source(self) -> None:
        """`en.json` 里不许有死 key（改了中文原文就得同步改词典）。"""
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(here, "linx", "i18n", "en.json")
        table = json.load(open(path, encoding="utf-8"))
        used: set[str] = set()
        for p in glob.glob(os.path.join(here, "linx", "**", "*.py"), recursive=True):
            try:
                tree = ast.parse(open(p, encoding="utf-8").read())
            except SyntaxError:                       # pragma: no cover
                continue
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Name) and node.func.id == "tr"
                        and node.args and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)):
                    used.add(node.args[0].value)
        # ★ 1.9.77（§2.235）：表情名是**数据表驱动**的（`FEIQ_FACES` 统一映射），
        #   源码里没有 `tr("微笑")` 字面量 ⇒ 这类 key 要从表本身取，不能算死 key。
        data_keys = (
            self._face_names(here)
            | self._absence_labels(here)
            | self._table_keys(here)
            | self._skin_labels(here)
        )
        dead = [
            k for k in table
            if not k.startswith("_") and k not in used and k not in data_keys
        ]
        self.assertEqual(dead, [], f"en.json 里有源码中已不存在的 key：{dead[:5]}")


    @staticmethod
    def _table_keys(root: str) -> set[str]:
        """`TrTable(...)` 里的字符串也是数据 key（页签名、列名、菜单项）。

        这些表是**运行期**才翻译的，源码里没有 `tr("…")` 字面量 —— 判据不看它们
        就会把整批译文误删（这次真栽了：12 个设置页签全被清掉）。
        """
        out: set[str] = set()
        for p in glob.glob(os.path.join(root, "linx", "**", "*.py"), recursive=True):
            try:
                tree = ast.parse(open(p, encoding="utf-8").read())
            except (OSError, SyntaxError):              # pragma: no cover
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "TrTable":
                    for c in ast.walk(node):
                        if isinstance(c, ast.Constant) and isinstance(c.value, str):
                            out.add(c.value)
        return out

    @staticmethod
    def _absence_labels(root: str) -> set[str]:
        """`ABSENCE_STATES` 的 10 条状态文案也是数据表驱动（`tr(ABSENCE_STATES…)`）。"""
        path = os.path.join(root, "linx", "protocol", "constants.py")
        try:
            tree = ast.parse(open(path, encoding="utf-8").read())
        except (OSError, SyntaxError):                    # pragma: no cover
            return set()
        out: set[str] = set()
        for node in ast.walk(tree):
            targets = []
            if isinstance(node, ast.Assign):
                targets = [getattr(t, "id", "") for t in node.targets]
            elif isinstance(node, ast.AnnAssign):
                targets = [getattr(node.target, "id", "")]
            if "ABSENCE_STATES" not in targets:
                continue
            value = getattr(node, "value", None)
            if isinstance(value, ast.Dict):
                for v in value.values:
                    if isinstance(v, ast.Constant) and isinstance(v.value, str):
                        out.add(v.value)
        return out

    @staticmethod
    def _skin_labels(root: str) -> set[str]:
        """皮肤名是 `Palette(label="…")` 数据表驱动，`skin_labels()` 运行时才 tr。"""
        path = os.path.join(root, "linx", "ui", "theme.py")
        try:
            tree = ast.parse(open(path, encoding="utf-8").read())
        except (OSError, SyntaxError):                    # pragma: no cover
            return set()
        out: set[str] = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            for kw in node.keywords:
                if kw.arg == "label" and isinstance(kw.value, ast.Constant):
                    if isinstance(kw.value.value, str):
                        out.add(kw.value.value)
        return out

    @staticmethod
    def _face_names(root: str) -> set[str]:
        """从 emoticons 源文件里取出 96 个表情显示名（避免 import Qt）。"""
        path = os.path.join(root, "linx", "ui", "emoticons.py")
        try:
            tree = ast.parse(open(path, encoding="utf-8").read())
        except (OSError, SyntaxError):                    # pragma: no cover
            return set()
        out: set[str] = set()
        for node in ast.walk(tree):
            # 表可能是 `X = (...)`，也可能是带类型注解的 `X: tuple[...] = (...)`
            if isinstance(node, ast.Assign):
                names = [getattr(t, "id", "") for t in node.targets]
            elif isinstance(node, ast.AnnAssign):
                names = [getattr(node.target, "id", "")]
            else:
                continue
            if "_FACES_AS_STORED" not in names:
                continue
            value = getattr(node, "value", None)
            if not isinstance(value, (ast.Tuple, ast.List)):
                continue
            for el in value.elts:
                if isinstance(el, ast.Tuple) and el.elts:
                    first = el.elts[0]
                    if isinstance(first, ast.Constant) and isinstance(first.value, str):
                        out.add(first.value)
        return out


    def test_about_dialog_has_no_vendor_wording(self) -> None:
        """★ 1.9.83：关于窗去掉「原版客户端/复写」，保留用户要求的飞秋互通说明。"""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(root, "linx", "i18n", "en.json")
        with open(path, encoding="utf-8") as fh:
            table = json.load(fh)
        keys = [key for key in table if "<h3>{0} {1}</h3>" in key]
        self.assertEqual(len(keys), 1, f"关于窗文案没找到：{keys}")
        key = keys[0]
        for word in ("原版客户端", "原程序", "复写"):
            self.assertNotIn(word, key, f"关于窗还留着「{word}」")
        self.assertIn("可与局域网飞秋用户通讯、互传文件", key)
        self.assertIn("feiq users", table[key].lower())
        self.assertIn("independent implementation", table[key].lower())


class TestDictionaryPackaging(unittest.TestCase):
    """★ 1.9.81：源码翻译再全，没打进产物也等于没做。"""

    def test_spec_includes_i18n_json(self) -> None:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        spec = os.path.join(root, "packaging", "linx.spec")
        text = open(spec, encoding="utf-8").read()
        self.assertIn("_I18N_DIR", text, "打包配置没引用 i18n 目录")
        self.assertIn('endswith(".json")', text, "打包配置没收集 JSON 词典")
        self.assertIn(
            'os.path.join("linx", "i18n")',
            text,
            "词典没被放进产物的 linx/i18n/ 目录",
        )

    def test_lookup_also_checks_frozen_paths(self) -> None:
        from linx.i18n import _table_paths

        paths = _table_paths("en")
        self.assertTrue(any(p.endswith(os.path.join("linx", "i18n", "en.json"))
                            for p in paths))
        self.assertTrue(any("linx" in p and "i18n" in p for p in paths))


if __name__ == "__main__":
    unittest.main()
