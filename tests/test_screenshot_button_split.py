# -*- coding: utf-8 -*-
"""截图按钮 = **剪刀 + 独立的小 ▾**（§2.175，1.9.32）。

用户两条要求：

1. 「**现有的各种聊天窗的截图图标能换成一把剪刀吗？**」
2. 「**这个选项不是在原截图图标上分出一部分实现的，是单独的一个下拉箭头。改下**」
   （给了原版截图：剪刀图标一颗、右侧一枚独立的小三角，点三角才拉出
   「截图时隐藏当前窗口 / 截图时显示当前窗口」）

以前是 ``MenuButtonPopup`` —— 在**同一颗**按钮里切走 8~11px 给箭头，图标被挤到
左边、箭头又小又贴边，正好是用户说的"从图标里分出一部分"。现在改成
**两个控件**：``shot_btn``（剪刀，点了直接截图）+ ``shot_arrow``（小 ▾，
``InstantPopup`` 拉菜单），三个聊天窗（单聊 / 群聊 / 与多人对话）形态一致。

跑法（``tests/`` 没有 ``__init__.py``，必须显式列模块名）::

    python -m unittest tests.test_screenshot_button_split -q
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("LINX_HOME", tempfile.mkdtemp(prefix="linx_test_shotbtn_"))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication, QToolButton  # noqa: E402

_qapp = QApplication.instance() or QApplication([])

from linx.core.application import LinxApp  # noqa: E402
from linx.ui import icons  # noqa: E402
from linx.ui import widgets as ui_widgets  # noqa: E402
from linx.ui.chat_window import ChatWindow  # noqa: E402
from linx.ui.group_chat import GroupChatWindow  # noqa: E402
from linx.ui.multi_chat import MultiChatWindow  # noqa: E402
from linx.ui.theme import get_palette  # noqa: E402

PEER_IP = "172.19.118.198"
GROUP_ID = "g1"


def _menu_of(win):
    """三窗的截图菜单属性名统一是 ``_shot_menu``（单聊窗以前叫 ``shot_menu``）。"""
    return getattr(win, "_shot_menu", None)


class TestScissorsIcon(unittest.TestCase):
    def test_icons_are_registered_and_drawable(self) -> None:
        names = icons.available()
        self.assertIn("scissors", names, "剪刀图标没注册进 _DRAWERS")
        self.assertIn("caret-down", names, "▾ 图标没注册进 _DRAWERS")
        for name in ("scissors", "caret-down"):
            px = icons.pixmap(name, "#333333", 17)
            self.assertFalse(px.isNull(), f"{name} 画不出来")
            self.assertGreater(px.width(), 10)

    def test_scissors_has_ink_in_both_halves(self) -> None:
        """左半是握环、右半是刀口 —— 只有一半有墨迹说明画歪了。"""
        img = icons.pixmap("scissors", "#000000", 32).toImage()
        left = right = 0
        for y in range(img.height()):
            for x in range(img.width()):
                if (img.pixel(x, y) >> 24) & 0xFF:
                    if x < img.width() / 2:
                        left += 1
                    else:
                        right += 1
        self.assertGreater(left, 5, "剪刀左半边（握环）没有墨迹")
        self.assertGreater(right, 5, "剪刀右半边（刀口）没有墨迹")

    def test_arrow_is_actually_visible_at_its_display_size(self) -> None:
        """▾ 在**实际显示的 10px** 下必须够大 —— 这是 1.9.32 的教训。

        用户原话：「剪刀出来了，小箭头呢？」。第一版三角只占画布 2.6~13.4，
        按 13px 图标算出来 8.8×6.7 px，又在 22px 高的一行里，真机上远看就是
        一个小点，和"没有"没区别。**「pixmap 不空」不等于「看得见」** ——
        所以这里量墨迹的**包围盒**，不是断言 `isNull()`。

        ★ 1.9.37（§2.183）按钮从 18px 窄到 10px，图标跟着到 10px；三角是
        实心且**画满整个画布**的，所以 10px 下墨迹仍是满宽 10、高 6 —— 阈值
        按"至少占 9/10 宽、5/6 高"钉住，别让它悄悄缩回去。
        """
        img = icons.pixmap("caret-down", "#000000", 10).toImage()
        xs: list[int] = []
        ys: list[int] = []
        for y in range(img.height()):
            for x in range(img.width()):
                if ((img.pixel(x, y) >> 24) & 0xFF) > 128:   # 只看实心墨迹
                    xs.append(x)
                    ys.append(y)
        self.assertTrue(xs, "▾ 在 10px 下一点墨迹都没有")
        width = max(xs) - min(xs) + 1
        height = max(ys) - min(ys) + 1
        self.assertGreaterEqual(width, 9, f"▾ 只有 {width}px 宽，真机上看不见")
        self.assertGreaterEqual(height, 5, f"▾ 只有 {height}px 高，真机上看不见")


class _Windows:
    """三个聊天窗的构造夹具（形态必须一致，所以一起测）。"""

    def build(self) -> dict[str, object]:
        app = LinxApp()
        app.settings.chat_groups = [
            {"id": GROUP_ID, "name": "ttt", "wire_gid": "872271e5",
             "members": [PEER_IP]}
        ]
        app.engine._groups = None          # noqa: SLF001
        palette = get_palette("fluent")
        chat = ChatWindow(app, PEER_IP, palette=palette)
        group = GroupChatWindow(app, GROUP_ID, palette=palette)
        multi = MultiChatWindow(app, palette=palette)
        for win in (chat, group, multi):
            self.addCleanup(win.deleteLater)
        return {"单聊": chat, "群聊": group, "多人对话": multi}


class TestSplitShotButton(unittest.TestCase, _Windows):
    def setUp(self) -> None:
        self.wins = self.build()

    def test_every_chat_window_has_scissors_and_a_separate_arrow(self) -> None:
        for label, win in self.wins.items():
            with self.subTest(window=label):
                btn = win.shot_btn
                arrow = win.shot_arrow
                self.assertIsNot(btn, arrow, f"{label}：箭头和剪刀是同一颗按钮")
                self.assertIsNone(btn.menu(), f"{label}：剪刀上还挂着菜单（没拆干净）")
                self.assertNotEqual(
                    btn.popupMode(), QToolButton.MenuButtonPopup,
                    f"{label}：还在用 MenuButtonPopup（就是从图标里切一块）",
                )
                # ★★ §2.177：箭头**不许**用 setMenu + InstantPopup。Qt 会把按钮
                #    当 ToolButtonHasMenu，在右下角再画一枚系统小三角，还要占
                #    内容区（实测 14px 自绘 ▾ 被压成 ~9px + 底部一块碎片）——
                #    用户看到的就是「剪刀出来了，小箭头呢？」。
                self.assertIsNone(
                    arrow.menu(),
                    f"{label}：箭头还挂着 setMenu ⇒ Qt 会多画系统小三角并把图标压小",
                )
                self.assertIsNotNone(_menu_of(win), f"{label}：截图菜单根本没建")
                self.assertLess(arrow.width(), btn.width() + 8,
                                f"{label}：箭头比图标还宽，不像「小箭头」了")

    def test_arrow_is_half_width_in_all_three_windows(self) -> None:
        """三窗的箭头按钮 / 图标尺寸 + QSS 规则（§2.176 / §2.183 的回归锁）。

        ★ QSS 那条不能省：``#editIconArrow`` 若没有自己的规则，会落到更通用的
        ``QToolButton``（padding: 4px 8px），内容区被压成 0 —— 表现就是
        「剪刀在、箭头不见了」，和尺寸太小的症状一模一样。

        ★ 1.9.37（§2.183）用户：``这个下三角按钮能不能窄一半的宽度？``
        18 → **10**（图标 14 → 10）。所以那条基础规则里的 1px 边框也必须去掉
        （10px 的按钮再扣 2px 就只剩 8px，图标被裁）。
        """
        from linx.ui.multi_chat import MultiChatWindow      # noqa: F401
        from linx.ui import theme

        for label, win in self.wins.items():
            with self.subTest(window=label):
                arrow = win.shot_arrow
                self.assertEqual(arrow.width(), 10,
                                 f"{label}：箭头按钮宽 {arrow.width()}px（应为 10）")
                self.assertEqual(arrow.iconSize().width(), 10,
                                 f"{label}：箭头图标 {arrow.iconSize().width()}px（应为 10）")

        qss = theme.build_qss(theme.get_palette("fluent"))
        self.assertIn("QToolButton#editIconArrow", qss,
                      "QSS 里没有 #editIconArrow 规则 ⇒ 会落到通用 padding，图标被压没")
        block = qss.split("QToolButton#editIconArrow {", 1)[1].split("}", 1)[0]
        self.assertIn("padding: 0px", block)
        self.assertIn("border: none", block,
                      "1px 边框会吃掉 10px 按钮的 2px 内容区，图标被裁")

    def test_arrow_menu_is_the_hide_show_pair(self) -> None:
        for label, win in self.wins.items():
            with self.subTest(window=label):
                texts = [a.text() for a in _menu_of(win).actions()]
                self.assertEqual(texts, [ui_widgets.SCREENSHOT_HIDE_TEXT,
                                         ui_widgets.SCREENSHOT_SHOW_TEXT])

    def test_arrow_menu_sets_the_shared_setting(self) -> None:
        win = self.wins["单聊"]
        hide_action = _menu_of(win).actions()[0]
        hide_action.trigger()
        self.assertTrue(win.app.settings.screenshot_hide_window,
                        "选了「截图时隐藏当前窗口」没写回配置")
        show_action = _menu_of(win).actions()[1]
        show_action.trigger()
        self.assertFalse(win.app.settings.screenshot_hide_window)

    def test_clicking_arrow_pops_the_menu_below_it(self) -> None:
        """点 ▾ 要真的把菜单弹出来（手动 exec，不靠 setMenu）。

        §2.177：``setMenu`` 会被 Qt 当成"这按钮有菜单"，在右下角补画系统小三角，
        还把图标内容区压小。所以改手动弹 —— 这条用例钉住"点了会调 popup"，
        否则哪天被改回 ``setMenu``，界面上又会多出那块碎片。
        """
        for label, win in self.wins.items():
            with self.subTest(window=label):
                calls: list[tuple] = []
                with patch.object(ui_widgets, "popup_menu_below",
                                  lambda btn, menu: calls.append((btn, menu))):
                    win.shot_arrow.click()
                self.assertEqual(len(calls), 1, f"{label}：点 ▾ 没弹菜单")
                self.assertIs(calls[0][0], win.shot_arrow)
                self.assertIs(calls[0][1], _menu_of(win))

    def test_clicking_scissors_starts_a_screenshot(self) -> None:
        """剪刀那颗点了要**直接截图**，不能只弹菜单。"""
        calls: list[str] = []
        with patch.object(ChatWindow, "_pick_screenshot",
                          lambda self: calls.append("shot")):
            win = ChatWindow(self.wins["单聊"].app, PEER_IP,
                             palette=get_palette("fluent"))
            self.addCleanup(win.deleteLater)
            win.shot_btn.click()
        self.assertEqual(calls, ["shot"])


if __name__ == "__main__":
    unittest.main()
