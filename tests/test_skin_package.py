"""皮肤包导入 / 导出测试。

官网 2013 版原文（id7）："可以把**皮肤颜色，自定义树型控件，透明度**做成
皮肤包导入导出"。原版是位图包（``.frs`` / ``.frt``），复写版没有位图皮肤，
所以换成一份 JSON（``.fsp``）—— 这个文件测的就是那份 JSON 的读写与校验。

重点在**坏数据**上：皮肤包是用户能手改、也是别人发过来的一份文件，
它必须做到"坏包只跳过自己、绝不打断启动"，而且非法颜色**不能被当成空串
写进 QSS**（那会让整条样式静默失效）。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from linx.ui import skin_package as skin  # noqa: E402
from linx.ui import theme  # noqa: E402


class TestSkinPackage(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = self._tmp.name
        self._env = {
            key: os.environ.get(key)
            for key in ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME")
        }
        for key in self._env:
            os.environ[key] = os.path.join(self.root, key)
            os.makedirs(os.environ[key], exist_ok=True)
        self._added: list[str] = []

    def tearDown(self) -> None:
        for key in self._added:
            theme.SKINS.pop(key, None)
        theme.set_tree_metrics(None)
        skin._LOADED.clear()  # noqa: SLF001
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    # -- 工具 ----------------------------------------------------------

    def _write(self, name: str, payload) -> str:
        path = os.path.join(self.root, name)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        return path

    def _package_path(self, name: str = "我的皮肤.fsp") -> str:
        path = os.path.join(self.root, name)
        skin.export_skin(
            path, theme.get_palette("steel"), name="我的皮肤", opacity=0.9
        )
        return path

    # -- 往返 ----------------------------------------------------------

    def test_export_import_roundtrip_keeps_every_color(self) -> None:
        """导出再导入，**每一个**颜色字段都要一模一样。

        字段表是自动从 :class:`Palette` 取的，就是为了防"加了一种颜色忘了
        同步皮肤包" —— 那种 bug 的表现是"导出的皮肤导入后少了一块颜色"。
        """
        palette = theme.get_palette("steel")
        path = self._package_path()
        raw = skin.read_skin(path)
        again = skin.palette_from_package(raw, "user:x")
        for field in skin.COLOR_FIELDS:
            self.assertEqual(
                getattr(again, field), getattr(palette, field),
                f"颜色字段 {field} 在皮肤包里走丢了",
            )

    def test_apple_chrome_survives_import(self) -> None:
        path = self._write(
            "apple-custom.fsp",
            {"format": skin.PACKAGE_FORMAT, "base": "steel", "chrome": "apple"},
        )
        palette = skin.palette_from_package(skin.read_skin(path), "user:applelike")
        self.assertEqual(palette.chrome, "apple")

    def test_export_records_base_and_tree(self) -> None:
        path = self._package_path()
        raw = skin.read_skin(path)
        self.assertEqual(raw["format"], skin.PACKAGE_FORMAT)
        self.assertEqual(raw["base"], "steel")
        self.assertEqual(raw["name"], "我的皮肤")
        self.assertEqual(raw["tree"], theme.TREE_DEFAULTS)
        self.assertAlmostEqual(skin.opacity_from_package(raw), 0.9, places=3)

    # -- 坏数据 --------------------------------------------------------

    def test_reject_not_a_package(self) -> None:
        """原版原话带着旧产品名，本版只保留句式（§2.147 去品牌）。"""
        for payload in ({"hello": "world"}, {"format": "other-tool"}, [1, 2, 3]):
            path = self._write("bad.fsp", payload)
            with self.assertRaises(skin.SkinPackageError) as ctx:
                skin.read_skin(path)
            self.assertEqual(str(ctx.exception), "不是皮肤包文件(*.fsp)")

    def test_reject_malformed_json(self) -> None:
        path = os.path.join(self.root, "bad2.fsp")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{ 这不是 json")
        with self.assertRaises(skin.SkinPackageError):
            skin.read_skin(path)

    def test_missing_file_reports_load_error(self) -> None:
        with self.assertRaises(skin.SkinPackageError) as ctx:
            skin.read_skin(os.path.join(self.root, "不存在.fsp"))
        self.assertIn("皮肤包加载出错", str(ctx.exception))

    def test_partial_colors_inherit_base(self) -> None:
        """手写的皮肤包通常只改几个颜色 —— 其余必须继承 base，不是变空。"""
        path = self._write(
            "tiny.fsp",
            {
                "format": skin.PACKAGE_FORMAT,
                "base": "steel",
                "colors": {"primary": "#123456"},
            },
        )
        raw = skin.read_skin(path)
        palette = skin.palette_from_package(raw, "user:tiny")
        self.assertEqual(palette.primary, "#123456")
        base = theme.get_palette("steel")
        self.assertEqual(palette.panel_bg, base.panel_bg)
        # §2.34：fluent 这类现代皮肤允许**分区字段留空**（QSS 走 Palette 的
        # `_c` 回退属性）—— 所以断言口径改为：核心字段必须非空；留空的
        # 分区字段必须有同名 `_c` 回退且非空，QSS 才不会拿到空色值。
        core = (
            "primary", "primary_dark", "primary_light", "accent",
            "window_bg", "panel_bg", "list_bg", "border",
            "text", "text_muted", "bubble_in",
        )
        for f in core:
            self.assertTrue(getattr(palette, f), f"{f} 是核心字段，不能为空")
        # 可空分区字段 → Palette 上回退属性的映射（命名不完全规则：
        # chat_*_bg 的回退去掉 _bg；title/profile 用 a/b 端点）
        fallback_map = {
            "title_from": ("title_a", "title_b"),
            "title_to": ("title_b", "title_a"),
            "profile_from": ("profile_a", "profile_b"),
            "profile_to": ("profile_b", "profile_a"),
            "chat_tool_bg": ("chat_tool_c",),
            "chat_edit_bg": ("chat_edit_c",),
            "chat_foot_bg": ("chat_foot_c",),
            "chat_side_bg": ("chat_side_c",),
            "chat_view_bg": ("chat_view_c",),
            "notice_bg": ("notice_bg_c",),
            "notice_fg": ("notice_fg_c",),
            "notice_link": ("notice_link_c",),
            "icon_bar_bg": ("icon_bar_c",),
            "bottom_bar_bg": ("bottom_bar_c",),
            "group_fg": ("group_fg_c",),
            "peer_fg": ("peer_fg_c",),
            "peer_sub_fg": ("peer_sub_fg_c",),
        }
        for f in skin.COLOR_FIELDS:
            if getattr(palette, f):
                continue
            names = fallback_map.get(f, (f + "_c",))
            self.assertTrue(
                any(getattr(palette, n, None) for n in names),
                f"{f} 留空就必须有 {names} 回退属性兜底",
            )

    def test_invalid_colors_are_dropped_not_applied(self) -> None:
        """空串 / 乱码色**绝不能**被当成有效值写进 QSS —— 空色值会让整条样式失效。"""
        path = self._write(
            "badcolor.fsp",
            {
                "format": skin.PACKAGE_FORMAT,
                "base": "steel",
                "colors": {"primary": "", "accent": "不是颜色", "border": None},
            },
        )
        raw = skin.read_skin(path)
        palette = skin.palette_from_package(raw, "user:badcolor")
        base = theme.get_palette("steel")
        self.assertEqual(palette.primary, base.primary)
        self.assertEqual(palette.accent, base.accent)
        self.assertEqual(palette.border, base.border)

    def test_unknown_base_falls_back_to_default_skin(self) -> None:
        path = self._write(
            "future.fsp",
            {"format": skin.PACKAGE_FORMAT, "base": "未来的皮肤", "colors": {}},
        )
        palette = skin.palette_from_package(skin.read_skin(path), "user:future")
        self.assertEqual(palette.primary, theme.get_palette(theme.DEFAULT_SKIN).primary)

    # -- 树度量 / 透明度 -----------------------------------------------

    def test_tree_metrics_clamped(self) -> None:
        path = self._write(
            "tree.fsp",
            {
                "format": skin.PACKAGE_FORMAT,
                "base": "steel",
                "tree": {"peer_row": 9999, "group_row": "abc", "indent": -5},
            },
        )
        metrics = skin.tree_from_package(skin.read_skin(path))
        self.assertEqual(metrics["peer_row"], skin.TREE_LIMITS["peer_row"][1])
        self.assertEqual(metrics["group_row"], theme.TREE_DEFAULTS["group_row"])
        self.assertEqual(metrics["indent"], skin.TREE_LIMITS["indent"][0])

    def test_opacity_clamped(self) -> None:
        self.assertEqual(skin.clamp_opacity(0.01), skin.OPACITY_MIN)
        self.assertEqual(skin.clamp_opacity(9), skin.OPACITY_MAX)
        self.assertEqual(skin.clamp_opacity("没法看"), skin.OPACITY_MAX)
        self.assertEqual(skin.clamp_opacity(float("nan")), skin.OPACITY_MAX)

    def test_tree_metric_override_and_reset(self) -> None:
        """覆盖点是"可撤销"的：清空后必须回到 §2.19 实测的原版值。"""
        theme.set_tree_metrics({"peer_row": 22})
        self.assertEqual(theme.tree_metric("peer_row"), 22)
        self.assertEqual(theme.tree_metric("group_row"), 18)  # 没覆盖的仍是原版值
        theme.set_tree_metrics(None)
        self.assertEqual(theme.tree_metric("peer_row"), 36)
        self.assertEqual(theme.tree_metric("indent"), 0)

    # -- 安装 / 启动加载 -----------------------------------------------

    def test_install_copies_registers_and_survives_restart(self) -> None:
        source = self._package_path()
        target, raw = skin.install_skin(source)
        key = skin.skin_key(target)
        self._added.append(key)
        self.assertTrue(key.startswith("user:"))
        self.assertTrue(os.path.isfile(target))
        self.assertTrue(os.path.isdir(skin.user_skin_dir()))
        self.assertIn(key, theme.SKINS)

        # "重启"：清掉内存里的注册表，再从皮肤目录读一遍
        theme.SKINS.pop(key, None)
        again = skin.register_package  # 只是保持引用，避免 lint 说没用它
        self.assertTrue(callable(again))
        self.assertEqual(skin.load_user_skins(), 1)
        self.assertIn(key, theme.SKINS)
        self.assertEqual(
            skin.tree_metrics_for(key), skin.tree_from_package(raw),
        )

    def test_broken_package_in_skin_dir_is_skipped(self) -> None:
        """一个手改坏的包**不能**让程序起不来，也不能挡住同目录里好的包。"""
        good = self._package_path()
        target, _ = skin.install_skin(good)
        self._added.append(skin.skin_key(target))
        with open(os.path.join(skin.user_skin_dir(), "坏包.fsp"), "w", encoding="utf-8") as fh:
            fh.write("{{{")
        with open(os.path.join(skin.user_skin_dir(), "笔记.txt"), "w", encoding="utf-8") as fh:
            fh.write("不是皮肤包")

        loaded = skin.load_user_skins()  # 不抛异常
        self.assertEqual(loaded, 1)
        self.assertIn(skin.skin_key(target), theme.SKINS)

    def test_user_skin_key_cannot_shadow_builtin(self) -> None:
        """包名叫 ``fluent.fsp`` 也压不掉内置默认皮肤 —— 那是用户唯一的退路。"""
        builtin = theme.SKINS["steel"]
        source = self._package_path("fluent.fsp")
        target, _ = skin.install_skin(source)
        key = skin.skin_key(target)
        self._added.append(key)
        self.assertEqual(key, "user:fluent")
        self.assertIs(theme.SKINS["steel"], builtin)
        self.assertEqual(theme.get_palette("steel").key, "steel")


if __name__ == "__main__":
    unittest.main(verbosity=2)
