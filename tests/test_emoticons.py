"""表情与富文本渲染测试。

这里最要紧的一条是 **HTML 转义**：聊天消息最终会变成 QLabel 的富文本，
如果用户发 ``<img src=...>`` 而不转义，就等于让任何能给你发消息的人
在你的客户端里注入任意内容。这是安全问题，不是排版问题。
"""

from __future__ import annotations

import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.ui import emoticons as emo  # noqa: E402

#: 渲染结果里表情位图的序号（``face_007.gif`` -> 7）；没有位图返回 None。
_FACE_SRC = re.compile(r'src="[^"]*face_(\d{3})\.gif"')


def face_index(html: str) -> int | None:
    """从渲染出来的 HTML 里取**表情位图序号**（1 起）。

    ★ 1.9.42（§2.192）起表情是**位图**，不再是 emoji 字符，所以判据必须
      断言"画的是第几张图"，而不是"输出里有没有某个 emoji"。
    """
    found = _FACE_SRC.search(html)
    return int(found.group(1)) if found else None


class TestEscape(unittest.TestCase):
    def test_html_escape(self) -> None:
        self.assertEqual(emo.escape_html("<b>hi</b>"), "&lt;b&gt;hi&lt;/b&gt;")
        self.assertEqual(emo.escape_html("a & b"), "a &amp; b")
        self.assertEqual(emo.escape_html('"quoted"'), "&quot;quoted&quot;")
        self.assertEqual(emo.escape_html("it's"), "it&#39;s")

    def test_render_escapes_before_replacing(self) -> None:
        """渲染结果里不能出现用户可控的裸标签。"""
        out = emo.render('<img src="http://evil/x.png">')
        self.assertNotIn("<img", out)
        self.assertIn("&lt;img", out)

    def test_render_script_injection(self) -> None:
        out = emo.render("<script>alert(1)</script>")
        self.assertNotIn("<script>", out)
        self.assertIn("&lt;script&gt;", out)

    def test_ampersand_not_double_escaped_by_emoji(self) -> None:
        # 转义后的 &amp; 不应再被当成 & 处理
        self.assertEqual(emo.escape_html("&amp;"), "&amp;amp;")


class TestCodeReplacement(unittest.TestCase):
    def test_known_code_becomes_emoji(self) -> None:
        self.assertEqual(emo.replace_codes("#(微笑)"), "🙂")

    def test_unknown_code_kept_verbatim(self) -> None:
        """未知代号原样保留 —— 猜错编码只是显示不好看，不能吞掉用户输入。"""
        self.assertEqual(emo.replace_codes("#(未知代号xyz)"), "#(未知代号xyz)")

    def test_unknown_code_can_be_dropped(self) -> None:
        self.assertEqual(
            emo.replace_codes("#(未知代号xyz)", keep_unknown=False), ""
        )

    def test_multiple_codes(self) -> None:
        out = emo.replace_codes("#(微笑)#(哭)")
        self.assertEqual(out, "🙂😢")

    def test_code_inside_sentence(self) -> None:
        self.assertEqual(emo.replace_codes("今天很开心#(大笑)"), "今天很开心😄")

    def test_empty_parens_not_replaced(self) -> None:
        self.assertEqual(emo.replace_codes("#()"), "#()")

    def test_render_full_pipeline(self) -> None:
        out = emo.render("你好 #(微笑) :)")
        self.assertIn("🙂", out, out)
        self.assertIn("你好", out)


class TestAsciiReplacement(unittest.TestCase):
    def test_longest_match_wins(self) -> None:
        """``:-)`` 必须整体匹配，不能被 ``:)`` 抢先吃掉一个字符。"""
        self.assertEqual(emo.replace_ascii(":-)"), "🙂")
        self.assertEqual(emo.replace_ascii(":)"), "🙂")

    def test_distinct_tokens(self) -> None:
        self.assertEqual(emo.replace_ascii(":D"), "😀")
        self.assertEqual(emo.replace_ascii(":("), "🙁")
        self.assertEqual(emo.replace_ascii("<3"), "❤️")

    def test_plain_colon_untouched(self) -> None:
        self.assertEqual(emo.replace_ascii("时间 12:30"), "时间 12:30")

    def test_face_inside_sentence(self) -> None:
        self.assertEqual(emo.replace_ascii("好吧 :) 那就这样"), "好吧 🙂 那就这样")


class TestMenu(unittest.TestCase):
    def test_menu_is_the_96_builtin_faces(self) -> None:
        """面板 = 原版那 96 个，顺序也照原版；``token`` 是**报文码**。

        这条同时守着"别再改回 ``#(代号)``"：那个语法原版不认，发过去就是
        一串纯文本（§2.189）。
        """
        items = emo.emoticon_menu()
        self.assertEqual(len(items), 96)
        self.assertEqual(
            [item.label for item in items], [name for name, _c, _e in emo.FEIQ_FACES]
        )
        for item in items:
            self.assertTrue(item.token.startswith("/"), item.token)
            self.assertFalse(item.token.startswith("#("), item.token)
            self.assertFalse(item.is_face)
            self.assertTrue(item.emoji, item.token)

    def test_panel_order_starts_with_smile(self) -> None:
        """面板第 1 格必须是「微笑」—— §2.191 的定案。

        1.9.39 把"扫文件的先后"当面板顺序，整张面板倒着排（第 1 格成了
        「爱情」）；用户按格子跟原版对照时看着"每个都错"。顺序的真正出处是
        exe 里那张指针数组。
        """
        self.assertEqual(
            [name for name, _c, _e in emo.FEIQ_FACES[:4]],
            ["微笑", "撇嘴", "色", "发呆"],
        )
        self.assertEqual(emo.FEIQ_FACES[0][1], "/:)")
        self.assertEqual(emo.FEIQ_FACES[-1][0], "爱情")
        self.assertEqual(emo.emoticon_menu(limit=1)[0].label, "微笑")

    def test_menu_limit(self) -> None:
        self.assertEqual(len(emo.emoticon_menu(limit=10)), 10)

    def test_all_codes_roundtrip_through_replace(self) -> None:
        """菜单里给出的每一项都必须是"能用的"——否则点了没反应。"""
        for item in emo.emoticon_menu():
            self.assertEqual(
                emo.replace_face_codes(item.token), item.emoji,
                f"报文码 {item.token} 与表情 {item.emoji} 不匹配",
            )
            # 位图已移除：渲染管线必须回退到该码对应的 emoji
            self.assertIn(
                item.emoji, emo.render(item.token),
                f"{item.token} 渲染后没显示 {item.emoji}",
            )


class TestWireCodes(unittest.TestCase):
    """§2.189：和原版互发表情，靠的是**报文码**而不是我们自己的显示方式。

    取证来源：``tools/_dump_faces.py`` 从原版程序里解出的 96 条
    「名字 + 码」。历史记录里原版实际发来的是 ``'/:)'`` —— 这就是判据锚点。
    """

    def test_table_shape(self) -> None:
        self.assertEqual(len(emo.FEIQ_FACES), 96)
        codes = [code for _n, code, _e in emo.FEIQ_FACES]
        self.assertEqual(len(set(codes)), len(codes), "报文码必须唯一")
        names = [n for n, _c, _e in emo.FEIQ_FACES]
        dupes = sorted({n for n in names if names.count(n) > 1})
        self.assertEqual(
            dupes, ["困"],
            "原版里只有『困』是两张图（/:Z 打瞌睡、/|-) 睡着了）；"
            "出现别的重名说明表被手工改过",
        )
        for name, code, emoji in emo.FEIQ_FACES:
            self.assertTrue(name and emoji, code)
            self.assertTrue(code.startswith("/"), code)

    def test_both_prefixes_are_kept(self) -> None:
        """``/:`` 与 ``/;`` 两种前缀**都要有** —— 统一成一种就有一半对不上。"""
        prefixes = {code[:2] for _n, code, _e in emo.FEIQ_FACES}
        self.assertIn("/:", prefixes)
        self.assertIn("/;", prefixes)
        self.assertEqual(emo.replace_face_codes("/;gift"), "🎁")
        self.assertEqual(emo.replace_face_codes("/;weak"), "😞")
        self.assertEqual(emo.replace_face_codes("/:rose"), "🌹")

    def test_code_peer_actually_sent(self) -> None:
        """原版发来的 ``'/:)'`` 必须显示成微笑 emoji，且不残留报文码。"""
        out = emo.render("/:)")
        self.assertIn("🙂", out)
        self.assertNotIn("/:)", out)

    def test_ascii_table_does_not_steal_the_code(self) -> None:
        """``/:)`` 里的 ``:)`` 不能被 ASCII 表抢先 —— 否则屏幕上只剩一个 ``/``。"""
        for code in ("/:)", "/:D", "/:|"):
            with self.subTest(code=code):
                out = emo.render(code)
                self.assertIn(emo.FACE_CODE_TO_EMOJI[code], out, out)
                # 码本身不能漏在正文里（"只剩一个斜杠"就是这么来的）
                self.assertNotIn(code, out)

    def test_codes_with_angle_brackets_survive_escaping(self) -> None:
        """``/:<`` ``/:>`` ``/<rotate>`` 里带 ``<>``：码要先于 HTML 转义。"""
        for code in ("/:<", "/:>", "/<rotate>"):
            with self.subTest(code=code):
                out = emo.render(code)
                self.assertIn(emo.FACE_CODE_TO_EMOJI[code], out, out)
                self.assertNotIn("&lt;", out)

    def test_longest_code_wins(self) -> None:
        """``/:'(``（大哭）不能被 ``/:(``（难过）抢先。"""
        out_cry = emo.render("/:'(")
        out_sad = emo.render("/:(")
        self.assertIn(emo.FACE_CODE_TO_EMOJI["/:'("], out_cry, out_cry)
        self.assertIn(emo.FACE_CODE_TO_EMOJI["/:("], out_sad, out_sad)
        self.assertNotEqual(
            emo.FACE_CODE_TO_EMOJI["/:'("], emo.FACE_CODE_TO_EMOJI["/:("]
        )

    def test_letter_ending_code_needs_a_boundary(self) -> None:
        """``/:g``（饥饿）是字母结尾的码，不能把 ``/:good`` 吃掉两个字符。"""
        self.assertEqual(emo.replace_face_codes("/:good"), "/:good")
        self.assertEqual(emo.replace_face_codes("/:g"), "🍽️")
        self.assertEqual(emo.replace_face_codes("/:g好饿"), "🍽️好饿")

    def test_unknown_code_left_alone(self) -> None:
        self.assertEqual(emo.replace_face_codes("/:不存在的码"), "/:不存在的码")

    def test_code_inside_a_sentence(self) -> None:
        out = emo.render("收到/:)好的/:rose")
        self.assertNotIn("<img", out, "位图已移除，不该再生成 <img>")
        self.assertIn("收到", out)
        self.assertIn("好的", out)
        self.assertIn("🙂", out)
        self.assertIn("🌹", out)
        self.assertNotIn("/:)", out)
        self.assertNotIn("/:rose", out)

    def test_plain_slash_paths_untouched(self) -> None:
        """路径/URL 里也可能出现 ``/:``，别把 ``/:path`` 这类当成表情吃掉。"""
        self.assertEqual(emo.replace_face_codes("C:/Users/abc/x.txt"), "C:/Users/abc/x.txt")
        self.assertEqual(
            emo.replace_face_codes("http://host/:path/to"), "http://host/:path/to"
        )

    def test_legacy_hash_syntax_still_renders(self) -> None:
        """老消息里存的是 ``#(微笑)``，必须还能显示 —— 和 ``/:)`` 同一个 emoji。"""
        out = emo.render("#(微笑)")
        self.assertIn("🙂", out)
        self.assertNotIn("#(", out)

    def test_every_code_has_a_distinct_name_mapping(self) -> None:
        for name, code, _e in emo.FEIQ_FACES:
            self.assertEqual(emo.FACE_CODE_TO_NAME[code], name)


class TestCustomFaces(unittest.TestCase):
    def test_dir_created(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            folder = emo.custom_face_dir(tmp)
            self.assertTrue(os.path.isdir(folder))
            self.assertTrue(folder.endswith("CustomFace"))
            self.assertEqual(emo.list_custom_faces(tmp), [])

    def test_import_and_list(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            src_dir = os.path.join(tmp, "src")
            os.makedirs(src_dir)
            png = os.path.join(src_dir, "脸.png")
            with open(png, "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\n")  # 内容不重要，只看扩展名

            added = emo.import_custom_faces([png], tmp)
            self.assertEqual(added, 1)
            faces = emo.list_custom_faces(tmp)
            self.assertEqual(len(faces), 1)
            self.assertTrue(faces[0].endswith("脸.png"))

    def test_import_same_name_does_not_overwrite(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            src_dir = os.path.join(tmp, "src")
            os.makedirs(src_dir)
            png = os.path.join(src_dir, "dup.gif")
            with open(png, "wb") as fh:
                fh.write(b"GIF89a")

            emo.import_custom_faces([png], tmp)
            emo.import_custom_faces([png], tmp)
            self.assertEqual(len(emo.list_custom_faces(tmp)), 2)

    def test_non_image_ignored(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            txt = os.path.join(tmp, "note.txt")
            with open(txt, "w", encoding="utf-8") as fh:
                fh.write("not an image")
            self.assertEqual(emo.import_custom_faces([txt], tmp), 0)


class TestEmoticonGroups(unittest.TestCase):
    """§四 第一批 #44：表情分组（官网"表情分组，方便对表情进行分组管理显示"）。

    分组逻辑刻意做成**不依赖 Qt** 的 :class:`emo.EmoticonStore`，所以这里
    直接拿临时目录当数据目录跑，不用起窗口。
    """

    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.store = emo.EmoticonStore(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _png(self, name: str) -> str:
        folder = os.path.join(self.root, "src")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, name)
        with open(path, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n")
        return path

    # -- 基础 ----------------------------------------------------------

    def test_default_group_always_exists(self) -> None:
        self.assertEqual(self.store.group_names(), [emo.DEFAULT_GROUP])
        self.assertTrue(self.store.groups[0].builtin)

    def test_default_group_cannot_be_removed(self) -> None:
        """原版原话：``默认表情组不能删除!``。"""
        self.assertEqual(self.store.remove_group(0), "默认表情组不能删除!")
        self.assertEqual(self.store.group_names(), [emo.DEFAULT_GROUP])

    def test_default_group_cannot_be_renamed(self) -> None:
        self.assertEqual(self.store.rename_group(0, "别的名字"), "默认表情组不能改名!")
        self.assertEqual(self.store.group_names(), [emo.DEFAULT_GROUP])

    def test_add_group_rejects_duplicate_and_blank(self) -> None:
        self.assertEqual(self.store.add_group(" 同事 "), "")
        self.assertEqual(self.store.group_names(), [emo.DEFAULT_GROUP, "同事"])
        self.assertEqual(self.store.add_group("同事"), "分组名称已存在!")  # 重名
        self.assertEqual(self.store.add_group("   "), "分组名称不能为空!")  # 空名
        self.assertEqual(self.store.group_names(), [emo.DEFAULT_GROUP, "同事"])

    def test_default_group_stays_first(self) -> None:
        self.store.add_group("A")
        self.store.add_group("B")
        self.assertEqual(self.store.group_names(), [emo.DEFAULT_GROUP, "A", "B"])
        # 默认组动不了
        self.assertFalse(self.store.move_group(0, 1))
        self.assertEqual(self.store.group_names(), [emo.DEFAULT_GROUP, "A", "B"])

    def test_move_group_up_and_down(self) -> None:
        self.store.add_group("A")
        self.store.add_group("B")
        self.assertTrue(self.store.move_group(2, -1))
        self.assertEqual(self.store.group_names(), [emo.DEFAULT_GROUP, "B", "A"])
        self.assertTrue(self.store.move_group(1, 1))
        self.assertEqual(self.store.group_names(), [emo.DEFAULT_GROUP, "A", "B"])
        # 到顶/到底了
        self.assertFalse(self.store.move_group(1, -1))
        self.assertFalse(self.store.move_group(2, 1))

    def test_rename_and_remove(self) -> None:
        self.store.add_group("A")
        self.assertEqual(self.store.rename_group(1, "B"), "")
        self.assertEqual(self.store.group_names(), [emo.DEFAULT_GROUP, "B"])
        self.assertEqual(self.store.remove_group(1), "")
        self.assertEqual(self.store.group_names(), [emo.DEFAULT_GROUP])
        self.assertEqual(self.store.remove_group(9), "您还没有选择要删除的分组!")

    # -- 持久化 --------------------------------------------------------

    def test_groups_survive_reload(self) -> None:
        self.store.add_group("同事")
        self.store.add_faces([self._png("a.png")], 1)
        again = emo.EmoticonStore(self.root)
        self.assertEqual(again.group_names(), [emo.DEFAULT_GROUP, "同事"])
        self.assertEqual(len(again.faces(1)), 1)

    def test_broken_config_falls_back_to_default(self) -> None:
        """配置文件被手工改坏了也必须能起来 —— 大不了回到"只有默认组"。"""
        with open(self.store.path, "w", encoding="utf-8") as fh:
            fh.write("{ this is not json")
        again = emo.EmoticonStore(self.root)
        self.assertEqual(again.group_names(), [emo.DEFAULT_GROUP])

    def test_config_with_garbage_items_is_tolerated(self) -> None:
        with open(self.store.path, "w", encoding="utf-8") as fh:
            fh.write('{"groups": [null, 3, "字符串组", {"name": "正常", "faces": [1, "b"]}]}')
        again = emo.EmoticonStore(self.root)
        self.assertEqual(again.group_names(), [emo.DEFAULT_GROUP, "字符串组", "正常"])
        self.assertEqual(again.faces(2), [])  # 不存在的路径读出来是空，但组还在

    # -- 表情增删 -------------------------------------------------------

    def test_add_faces_copies_into_face_dir(self) -> None:
        ok, fail = self.store.add_faces([self._png("x.png")], 0)
        self.assertEqual((ok, fail), (1, 0))
        faces = self.store.faces(0)
        self.assertEqual(len(faces), 1)
        self.assertTrue(os.path.isdir(os.path.dirname(faces[0])))
        self.assertTrue(faces[0].endswith("x.png"))

    def test_add_faces_skips_non_image(self) -> None:
        txt = os.path.join(self.root, "n.txt")
        with open(txt, "w", encoding="utf-8") as fh:
            fh.write("hi")
        self.assertEqual(self.store.add_faces([txt], 0), (0, 1))

    def test_add_same_file_twice_does_not_duplicate_entry(self) -> None:
        """同一张图加两次不该在组里出现两遍（第一次复制，第二次只登记）。"""
        png = self._png("x.png")
        self.store.add_faces([png], 0)
        self.store.add_faces(list(self.store.faces(0)), 0)
        self.assertEqual(len(self.store.faces(0)), 1)

    def test_remove_face_only_unregisters(self) -> None:
        """删表情**不动磁盘文件** —— 同一张图可能挂在别的组里。"""
        self.store.add_group("B")
        self.store.add_faces([self._png("x.png")], 0)
        path = self.store.faces(0)[0]
        self.store.add_faces([path], 1)
        self.assertTrue(self.store.remove_face(0, path))
        self.assertEqual(self.store.faces(0), [])
        self.assertTrue(os.path.isfile(path))
        self.assertEqual(len(self.store.faces(1)), 1)

    def test_missing_file_is_hidden_not_forgotten(self) -> None:
        self.store.add_faces([self._png("x.png")], 0)
        path = self.store.faces(0)[0]
        os.remove(path)
        self.assertEqual(self.store.faces(0), [])  # 读的时候跳过
        # 但配置里还留着 —— 硬盘挂回来还能用
        again = emo.EmoticonStore(self.root)
        self.assertIn(path, again.groups[0].faces)

    # -- 导入 / 导出 ----------------------------------------------------

    def test_import_folder_takes_only_images(self) -> None:
        folder = os.path.join(self.root, "lib")
        os.makedirs(folder)
        for name in ("1.gif", "2.png", "readme.txt"):
            with open(os.path.join(folder, name), "wb") as fh:
                fh.write(b"GIF89a")
        ok, fail = self.store.import_folder(folder, 0)
        self.assertEqual((ok, fail), (2, 0))
        self.assertEqual(len(self.store.faces(0)), 2)

    def test_import_folder_without_images(self) -> None:
        folder = os.path.join(self.root, "empty")
        os.makedirs(folder)
        self.assertEqual(emo.folder_faces(folder), [])
        self.assertEqual(self.store.import_folder(folder, 0), (0, 0))

    def test_export_group_copies_files_out(self) -> None:
        self.store.add_faces([self._png("x.png")], 0)
        out = os.path.join(self.root, "out")
        ok, fail = self.store.export_group(0, out)
        self.assertEqual((ok, fail), (1, 0))
        self.assertTrue(os.path.isfile(os.path.join(out, "x.png")))

    def test_export_all_counts_each_face_once(self) -> None:
        """同一张图挂在两个组里，导出全部时只导出一次。"""
        self.store.add_group("B")
        self.store.add_faces([self._png("x.png")], 0)
        path = self.store.faces(0)[0]
        self.store.add_faces([path], 1)
        out = os.path.join(self.root, "out")
        ok, _ = self.store.export_all(out)
        self.assertEqual(ok, 1)
        self.assertEqual(len(os.listdir(out)), 1)

    # -- 展示 ----------------------------------------------------------

    def test_default_group_menu_has_builtin_codes(self) -> None:
        items = self.store.menu(0)
        self.assertGreater(len(items), 20)
        self.assertTrue(all(not item.is_face for item in items))

    def test_face_items_appear_in_menu(self) -> None:
        self.store.add_faces([self._png("x.png")], 0)
        items = self.store.menu(0)
        faces = [item for item in items if item.is_face]
        self.assertEqual(len(faces), 1)
        self.assertEqual(faces[0].token, faces[0].face)
        self.assertFalse(faces[0].emoji)

    def test_custom_group_menu_is_faces_only(self) -> None:
        """自定义组不重复塞一遍内置代号表情。"""
        self.store.add_group("同事")
        self.assertEqual(self.store.menu(1), [])
        self.store.add_faces([self._png("x.png")], 1)
        items = self.store.menu(1)
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0].is_face)

    def test_out_of_range_group_is_empty_not_crash(self) -> None:
        self.assertEqual(self.store.menu(99), [])
        self.assertEqual(self.store.faces(-5), [])
        self.assertEqual(self.store.faces("不是数字"), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
