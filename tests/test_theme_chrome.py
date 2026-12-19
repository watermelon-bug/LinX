"""§2.111「原版格局」皮肤维度测试。

背景：用户 2026-11 的要求是"对齐下原版界面风格，但不要照抄配色"。做法是把
原版那套**形状与色阶走势**抽成一个维度（``Palette.chrome`` + ``radius``），
配色仍然是我们自己的（钢蓝 / 陶土）。

这里的断言全部来自 ``shots/_orig_now.bmp``（203×601 主窗实拍）的像素测量，
不是"觉得好看"：

* 原版每条横带都是**竖向渐变**，带间是**主色系 1px 刻痕**（y100/123/156/531）；
* 原版是**直角**（radius=0），不是现代 IM 的圆角；
* 原版图标行"当前这一格"是**纯白铺满整块 32px**，不是浅渐变；
* 原版好友列表底色是**白 → 主色浅调**的横向渐变。

另外两条"不能悄悄坏掉"的工程约束：

* ``classic`` 的 `meButton` 选择器必须写成**两级 ID**，否则被
  ``QFrame#bottomBar QToolButton``（特异性更高）盖成直角方块；
* 皮肤包必须把 ``chrome``/``radius`` 一起带走，否则"原版格局"导出去再导入
  会变成圆角的 modern。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from linx.ui import theme  # noqa: E402


CLASSIC = "steel"
#: 2026-12-19 用户要求皮肤菜单只留四套，fluent 等 modern 皮肤已删除。
#: 但 QSS 仍支持 modern 分支、皮肤包也能导出 modern chrome，所以这里用
#: 一个测试专用的 modern 调色板覆盖那条代码路径（不注册进 SKINS）。
from dataclasses import replace as _dc_replace  # noqa: E402

MODERN_PALETTE = _dc_replace(
    theme.get_palette(CLASSIC), key="modern_test", label="Modern 测试",
    chrome="modern", radius=12,
)
#: 1.10.18 起默认皮肤是 Apple 浅色（重新设计 UI）；classic 仍是可选皮肤，
#: 下面所有"原版格局"的判据都显式针对 CLASSIC 那一套，不随默认值漂移。
DEFAULT = "apple_light"


class TestChromeDimension(unittest.TestCase):
    def test_default_skin_is_the_apple_one(self) -> None:
        """默认皮肤 = Apple 浅色（新装用户第一眼看到的就是它）。"""
        self.assertEqual(theme.DEFAULT_SKIN, DEFAULT)
        self.assertTrue(theme.SKINS[DEFAULT].is_apple)
        # 列表顺序：Apple 两套排在最前，设置页下拉框里一眼就能看到
        self.assertEqual(theme.skin_labels()[0][0], DEFAULT)
        # 原版格局那一套还在，只是不再是默认
        self.assertTrue(theme.SKINS[CLASSIC].is_classic)
        self.assertTrue(theme.SKINS["apple_dark"].is_apple)
        self.assertTrue(theme.SKINS["apple_dark"].dark)

    def test_classic_is_square_and_modern_is_round(self) -> None:
        classic = theme.build_qss(theme.get_palette(CLASSIC))
        modern = theme.build_qss(MODERN_PALETTE)
        # 原版全是直角：控件那一档必须退化成 0
        self.assertIn("border-radius: 0px;", classic)
        self.assertNotIn("border-radius: 6px;", classic)
        # modern 保持圆角（这条是防回归：别把圆角档位写死成 0）
        self.assertIn("border-radius: 12px;", modern)

    def test_classic_has_band_seams_and_modern_does_not(self) -> None:
        """带间刻痕只加在 classic 上（modern 的"白底细线"观感不能被改掉）。"""
        classic = theme.build_qss(theme.get_palette(CLASSIC))
        modern = theme.build_qss(MODERN_PALETTE)
        for rule in ("QFrame#meHeader", "QFrame#iconBar", "QFrame#bottomBar"):
            self.assertIn(rule, classic)
        self.assertIn("QFrame#iconBar {\n    border-bottom: 1px solid", classic)
        self.assertNotIn("QFrame#iconBar {\n    border-bottom", modern)

    def test_seam_is_a_mid_tone_not_a_black_rule(self) -> None:
        """刻痕是"主色系中间调"，不是深色硬线（实测太黑会变成一条黑边）。"""
        p = theme.get_palette(CLASSIC)
        seam = theme.QColor(p.sep_c)
        primary = theme.QColor(p.primary)
        self.assertGreater(seam.lightness(), primary.lightness())
        # 窗口外框那一半反过来，要比主色更深（原版 #4b927a vs 刻痕 #69cdaf）
        self.assertLess(
            theme.QColor(p.frame_dark_c).lightness(), primary.lightness()
        )
        # modern 皮肤没有"刻痕"概念，sep_c 必须等于通用边框色
        self.assertEqual(MODERN_PALETTE.sep_c, MODERN_PALETTE.border)

    def test_active_tab_is_solid_white_in_classic(self) -> None:
        """原版图标行"当前这一格"是纯白铺满，不是浅渐变。"""
        classic = theme.build_qss(theme.get_palette(CLASSIC))
        self.assertIn(
            "QToolButton#iconTabActive {\n    background: #FFFFFF;", classic
        )
        modern = theme.build_qss(MODERN_PALETTE)
        self.assertIn("qlineargradient", modern.split("iconTabActive")[1][:200])

    def test_me_button_selector_needs_two_ids(self) -> None:
        """左下圆盘必须写两级 ID —— 一级会被底排那条规则盖成方块（实测踩过）。"""
        classic = theme.build_qss(theme.get_palette(CLASSIC))
        self.assertIn("QFrame#bottomBar QToolButton#meButton {", classic)
        self.assertIn("border-radius: 22px;", classic)

    def test_list_background_is_tinted_towards_the_chrome(self) -> None:
        """列表底色是**白 → 主色浅调**，不是"白 → 灰"（后者整片发灰）。"""
        from linx.ui.peer_tree import tree_bg_stops

        p = theme.get_palette(CLASSIC)
        stops = tree_bg_stops(p)
        self.assertEqual(stops[0][1], p.list_bg)
        self.assertEqual(stops[-1][1], p.primary_light)
        modern_stops = tree_bg_stops(MODERN_PALETTE)
        self.assertNotEqual(modern_stops[-1][1], MODERN_PALETTE.primary_light)


class TestTableSelectionContrast(unittest.TestCase):
    """§2.181：表格选中行必须"一眼看得出来"。

    用户 2026-11-22 原话：``选中的颜色对比几乎看不出来选中``（多人对话窗的用户表）。
    判据用 **WCAG 对比度**，不用"看着还行"：

    * 原先这里**没有** ``QTableWidget::item:selected`` 规则，落到默认 Highlight，
      窗口没焦点时是近灰白；
    * 直接拿 ``primary`` 当选中底也不够 —— desert 只有 1.43、apple 1.85、
      crystal 2.05（本测试的第二条断言就会挂）。
    """

    MIN = 4.5

    def test_every_skin_can_show_a_selected_row(self) -> None:
        for name, palette in theme.SKINS.items():
            with self.subTest(skin=name):
                bg, fg = theme._selection_pair(palette.list_bg, palette.primary)
                self.assertGreaterEqual(
                    theme._contrast_ratio(bg, palette.list_bg), self.MIN,
                    f"{name}: 选中底色和列表底色几乎一样",
                )
                self.assertGreaterEqual(
                    theme._contrast_ratio(fg, bg), self.MIN,
                    f"{name}: 选中行文字看不清",
                )

    def test_selection_pair_derives_readable_bg(self) -> None:
        """派生选中底必须始终满足对比度（不依赖某套已删的黄主色皮肤做反证）。"""
        for name, palette in theme.SKINS.items():
            with self.subTest(skin=name):
                fixed, _fg = theme._selection_pair(palette.list_bg, palette.primary)
                self.assertGreaterEqual(
                    theme._contrast_ratio(fixed, palette.list_bg), self.MIN
                )

    def test_qss_ships_the_rule_for_every_skin(self) -> None:
        for name, palette in theme.SKINS.items():
            with self.subTest(skin=name):
                qss = theme.build_qss(palette)
                bg, _fg = theme._selection_pair(palette.list_bg, palette.primary)
                self.assertIn("QTableWidget::item:selected", qss)
                # 非激活窗口也得有色（默认 Highlight 在失焦时是近灰白）
                self.assertIn("QTableWidget::item:selected:!active", qss)
                self.assertIn(f"background-color: {bg};", qss)


class TestSkinPackageCarriesChrome(unittest.TestCase):
    """§2.111：皮肤包要把 chrome/radius 一起带走，否则导出再导入会变形。"""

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

    def tearDown(self) -> None:
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def test_roundtrip_keeps_classic_chrome(self) -> None:
        from linx.ui import skin_package as skin

        path = os.path.join(self.root, "钢蓝.fsp")
        palette = theme.get_palette(CLASSIC)
        payload = skin.export_skin(path, palette, name="钢蓝")
        self.assertEqual(payload["chrome"], "classic")
        self.assertEqual(payload["radius"], 0)
        # chrome 不能被当成"颜色"塞进 colors（那个列表要过 QColor 校验）
        self.assertNotIn("chrome", payload["colors"])

        raw = skin.read_skin(path)
        back = skin.palette_from_package(raw, "mine", "钢蓝")
        self.assertEqual(back.chrome, "classic")
        self.assertEqual(back.radius, 0)
        self.assertEqual(back.primary, palette.primary)

    def test_bad_chrome_falls_back_to_base(self) -> None:
        from linx.ui import skin_package as skin

        base = theme.get_palette(CLASSIC)
        back = skin.palette_from_package(
            {"base": CLASSIC, "chrome": "圆角方形", "radius": "abc"}, "x"
        )
        self.assertEqual(back.chrome, "classic")
        self.assertEqual(back.radius, base.radius)

    def test_radius_is_clamped(self) -> None:
        from linx.ui import skin_package as skin

        back = skin.palette_from_package({"base": CLASSIC, "chrome": "modern",
                                          "radius": 999}, "x")
        self.assertEqual(back.radius, 12)


class TestDefaultSkinMigration(unittest.TestCase):
    """§2.111：默认皮肤 fluent → steel 必须**按版本号迁一次**。

    只改类默认值对老用户无效（``cls(**clean)`` 会把磁盘上的值读回来），
    这条坑 §2.75 已经踩过一次。
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = self._tmp.name
        self.path = os.path.join(self.root, "settings.json")
        self.downloads = os.path.join(self.root, "dl")
        os.makedirs(self.downloads, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, **extra) -> None:
        payload = {"download_dir": self.downloads, "user_name": "测试"}
        payload.update(extra)
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)

    def test_old_default_moves_to_the_new_one(self) -> None:
        from linx.store.config import Settings

        # v3 的老默认 fluent：先随 v4 迁到 steel，再随 v5 迁到 Apple 浅色
        self._write(version=3, skin="fluent")
        inst = Settings.load(self.path)
        self.assertEqual(inst.skin, DEFAULT)
        self.assertEqual(inst.version, 5)

    def test_v4_default_steel_moves_to_apple(self) -> None:
        """1.10.17 及以前的老默认值 steel（version=4）→ Apple 浅色。"""
        from linx.store.config import Settings

        self._write(version=4, skin="steel")
        inst = Settings.load(self.path)
        self.assertEqual(inst.skin, DEFAULT)
        self.assertEqual(inst.version, 5)

    def test_explicit_choice_is_left_alone(self) -> None:
        from linx.store.config import Settings

        self._write(version=3, skin="clay")
        self.assertEqual(Settings.load(self.path).skin, "clay")
        self._write(version=5, skin="steel")
        self.assertEqual(Settings.load(self.path).skin, "steel")

    def test_migration_runs_only_once(self) -> None:
        """迁过一次之后，用户再主动挑回 fluent / steel 就不能被改。"""
        from linx.store.config import Settings

        self._write(version=4, skin="fluent")
        self.assertEqual(Settings.load(self.path).skin, "fluent")
        self._write(version=5, skin="steel")
        self.assertEqual(Settings.load(self.path).skin, "steel")

    def test_class_default_is_the_apple_skin(self) -> None:
        from linx.store.config import Settings

        self.assertEqual(Settings().skin, DEFAULT)


if __name__ == "__main__":
    unittest.main()
