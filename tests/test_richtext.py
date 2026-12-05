"""``{/font;...;}`` 富文本标记 —— 回归测试。

这个文件里的样本全部是**真机数据**，不是编出来的：2026-10-11 用原版飞秋
3.0.0.1 给本客户端发了三条消息，本客户端把收到的原始正文原样写进了
``messages.body`` 列，下面 :data:`REAL_FEIQ_BODIES` 就是从那列里逐字抄的。

界面上曾经把整条标记当普通文本显示出来（截图里的
``你是谁 {/font;-16 0 0 0 400 0 0 0 134 0 0 2 32 微软雅黑 8404992;}``），
所以这里的核心回归就一条：**正文里不许再出现原始标记**。

字段语义的依据见 :mod:`linx.protocol.richtext` 的模块 docstring
（``LOGFONTW`` 14 字段逐位对应 + 颜色），下面 :class:`TestFieldMapping`
把它逐项钉住 —— 哪天解析被改坏，这里会立刻红。
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from linx.model.message import (  # noqa: E402
    Direction,
    Message,
    MessageKind,
    MessageState,
)
from linx.protocol import richtext as rt  # noqa: E402
from linx.store.history import History  # noqa: E402
from linx.ui import rich_text as view  # noqa: E402

#: 飞秋发给本客户端的三条真实正文（``messages.body`` 原文）。
#:
#: 三条的形状完全一致：``正文 + \\r + 标记``，只有正文不一样 ——
#: 这说明 ``\\r`` 是飞秋插入的**分隔符**（不是用户打的回车），
#: 也说明标记是**追在正文后面**的。
REAL_FEIQ_BODIES: tuple[str, ...] = (
    "你是谁\r{/font;-16 0 0 0 400 0 0 0 134 0 0 2 32 微软雅黑 8404992;}",
    "haha\r{/font;-16 0 0 0 400 0 0 0 134 0 0 2 32 微软雅黑 8404992;}",
    ".\r{/font;-16 0 0 0 400 0 0 0 134 0 0 2 32 微软雅黑 8404992;}",
)

REAL_FEIQ_RICH = REAL_FEIQ_BODIES[0]

#: ``{/font;`` 与 ``;}`` 之间的载荷，逐字照抄。
REAL_FEIQ_FONT_PAYLOAD = "-16 0 0 0 400 0 0 0 134 0 0 2 32 微软雅黑 8404992"

#: 上一轮截图里那个 12 字段的 ``<font=...>`` 写法。
#:
#: 对 feiq.exe 做全二进制字节扫描的结果是：``{/font;`` 命中 1 次
#: （偏移 10975908），``<font=`` 命中 **0 次**。所以它不是飞秋产生的，
#: 也**不能**被我们当成标记解析 —— 这里留一条测试把结论固定下来。
NOT_A_FEIQ_MARKER = "<font=16.0 0 400 0 0 0 134 0 0 32.32 微软雅黑 B4049B2>"


def _marker(payload: str) -> str:
    return f"{rt.MARKER_PREFIX}{payload}{rt.MARKER_SUFFIX}"


class TestRealSamples(unittest.TestCase):
    """真机样本：清洗结果与字段取值。"""

    def test_bodies_are_recognised_as_rich_text(self) -> None:
        for body in REAL_FEIQ_BODIES:
            with self.subTest(body=body):
                self.assertTrue(rt.has_markup(body))

    def test_markup_is_completely_removed(self) -> None:
        """核心回归：清洗后不能残留任何标记字符。"""
        expected = ("你是谁", "haha", ".")
        for body, want in zip(REAL_FEIQ_BODIES, expected):
            with self.subTest(body=body):
                got = rt.strip_markup(body)
                self.assertEqual(got, want)
                self.assertNotIn("{/font", got)
                self.assertNotIn("微软雅黑", got)
                self.assertNotIn("8404992", got)

    def test_separator_cr_is_consumed(self) -> None:
        """飞秋插在正文与标记之间的那个 ``\\r`` 要吃掉，否则气泡里多空行。"""
        self.assertNotIn("\r", rt.strip_markup(REAL_FEIQ_RICH))

    def test_only_one_run_for_a_trailing_marker(self) -> None:
        runs = rt.split_runs(REAL_FEIQ_RICH)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0].text, "你是谁")
        self.assertIsNotNone(runs[0].spec)


class TestFieldMapping(unittest.TestCase):
    """``LOGFONTW`` 14 字段 + 颜色，逐项钉住。"""

    def setUp(self) -> None:
        self.spec = rt.parse_payload(REAL_FEIQ_FONT_PAYLOAD)
        self.assertIsNotNone(self.spec, "真机载荷必须能解析")

    def test_logfont_fields(self) -> None:
        spec = self.spec
        assert spec is not None
        self.assertEqual(spec.height, -16, "lfHeight：负值表示按字符高度取")
        self.assertEqual(spec.width, 0, "lfWidth")
        self.assertEqual(spec.escapement, 0, "lfEscapement")
        self.assertEqual(spec.orientation, 0, "lfOrientation")
        self.assertEqual(spec.weight, 400, "lfWeight = FW_NORMAL")
        self.assertFalse(spec.italic, "lfItalic")
        self.assertFalse(spec.underline, "lfUnderline")
        self.assertFalse(spec.strikeout, "lfStrikeOut")
        self.assertEqual(spec.charset, 134, "lfCharSet = GB2312_CHARSET")
        self.assertEqual(spec.out_precision, 0, "lfOutPrecision")
        self.assertEqual(spec.clip_precision, 0, "lfClipPrecision")
        self.assertEqual(spec.quality, 2, "lfQuality = PROOF_QUALITY")
        self.assertEqual(spec.pitch_and_family, 32, "lfPitchAndFamily = FF_SWISS")

    def test_face_name_and_color(self) -> None:
        spec = self.spec
        assert spec is not None
        self.assertEqual(spec.family, "微软雅黑")
        self.assertEqual(spec.color, 8404992)

    def test_derived_values(self) -> None:
        spec = self.spec
        assert spec is not None
        self.assertAlmostEqual(spec.point_size, 12.0, msg="-16 逻辑单位 = 12pt@96dpi")
        self.assertEqual(spec.pixel_size, 16)
        self.assertFalse(spec.bold, "400 = FW_NORMAL，不算粗体")
        self.assertEqual(spec.rgb, (0, 64, 128), "COLORREF 0x00804000 → RGB(0,64,128)")
        self.assertEqual(spec.qss_color, "#004080")
        self.assertTrue(spec.has_color())

    def test_payload_roundtrip(self) -> None:
        spec = self.spec
        assert spec is not None
        self.assertEqual(spec.to_payload(), REAL_FEIQ_FONT_PAYLOAD)
        self.assertEqual(rt.parse_payload(spec.to_payload()), spec)
        self.assertEqual(spec.to_marker(), _marker(REAL_FEIQ_FONT_PAYLOAD))

    def test_fewer_than_fifteen_fields_is_rejected(self) -> None:
        """字段个数是 15（14 个 LOGFONT + 颜色），少一个就不认。

        上一轮截图里那个 12 字段的写法即使真的出现过，也不该被当成我们的
        格式去猜 —— 猜错比不解析更糟（会凭空改掉用户的字体）。
        """
        self.assertIsNone(rt.parse_payload("16.0 0 400 0 0 0 134 0 0 32.32 微软雅黑 B4049B2"))
        self.assertIsNone(rt.parse_payload("-16 0 0 0 400"))
        self.assertIsNone(rt.parse_payload(""))
        self.assertFalse(rt.has_markup(NOT_A_FEIQ_MARKER))

    def test_extra_leading_whitespace_is_tolerated(self) -> None:
        spec = rt.parse_payload("  " + REAL_FEIQ_FONT_PAYLOAD + "  ")
        self.assertIsNotNone(spec)
        assert spec is not None
        self.assertEqual(spec.family, "微软雅黑")


class TestSplitRuns(unittest.TestCase):
    """分段规则与兜底路径。"""

    def test_plain_text_yields_one_run_without_spec(self) -> None:
        runs = rt.split_runs("hello")
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0].text, "hello")
        self.assertIsNone(runs[0].spec)

    def test_empty_text_yields_no_runs(self) -> None:
        self.assertEqual(rt.split_runs(""), [])
        self.assertEqual(rt.strip_markup(""), "")

    def test_marker_styles_the_text_before_it(self) -> None:
        body = "答案" + _marker("-16 0 0 0 700 0 0 0 134 0 0 2 32 微软雅黑 255")
        runs = rt.split_runs(body)
        self.assertEqual([r.text for r in runs], ["答案"])
        spec = runs[0].spec
        assert spec is not None
        self.assertTrue(spec.bold)
        self.assertEqual(spec.qss_color, "#ff0000")

    def test_leading_marker_styles_the_text_after_it(self) -> None:
        """兜底：整条消息以标记开头时按"修饰后面"处理。"""
        body = _marker("-16 0 0 0 700 0 0 0 134 0 0 2 32 微软雅黑 255") + "答案"
        runs = rt.split_runs(body)
        self.assertEqual([r.text for r in runs], ["答案"])
        spec = runs[0].spec
        assert spec is not None
        self.assertTrue(spec.bold)

    def test_multiple_markers(self) -> None:
        body = (
            "红"
            + _marker("-16 0 0 0 700 0 0 0 134 0 0 2 32 微软雅黑 255")
            + "蓝"
            + _marker("-16 0 0 0 400 0 0 0 134 0 0 2 32 微软雅黑 16711680")
        )
        runs = rt.split_runs(body)
        self.assertEqual([r.text for r in runs], ["红", "蓝"])
        self.assertEqual(runs[0].spec and runs[0].spec.qss_color, "#ff0000")
        self.assertEqual(runs[1].spec and runs[1].spec.qss_color, "#0000ff")
        self.assertEqual(rt.strip_markup(body), "红蓝")

    def test_only_one_separator_newline_is_eaten(self) -> None:
        """用户真的手打了空行时，第二个回车必须保留。"""
        body = "第一行\r\r" + _marker(REAL_FEIQ_FONT_PAYLOAD)
        self.assertEqual(rt.strip_markup(body), "第一行\r")

    def test_face_name_with_spaces_is_kept_whole(self) -> None:
        body = "x" + _marker("-16 0 0 0 400 0 0 0 134 0 0 2 32 Microsoft YaHei UI 0")
        spec = rt.first_font(body)
        self.assertIsNotNone(spec)
        assert spec is not None
        self.assertEqual(spec.family, "Microsoft YaHei UI")

    def test_hex_colour_is_accepted(self) -> None:
        spec = rt.parse_payload("-16 0 0 0 400 0 0 0 134 0 0 2 32 宋体 0xff0000")
        self.assertIsNotNone(spec)
        assert spec is not None
        self.assertEqual(spec.qss_color, "#0000ff", "COLORREF 0x00FF0000 → 蓝")

    def test_malformed_marker_is_left_alone(self) -> None:
        """坏标记原样保留 —— 宁可显示怪东西，也不能吞掉用户的正常文本。"""
        body = "坏标签{/font;1 2 3;}尾巴"
        self.assertFalse(rt.has_markup(body))
        self.assertEqual(rt.strip_markup(body), body)
        self.assertEqual(rt.split_runs(body), [rt.Run(body)])

    def test_empty_payload_is_left_alone(self) -> None:
        body = "空{/font;;}标记"
        self.assertFalse(rt.has_markup(body))
        self.assertEqual(rt.strip_markup(body), body)

    def test_decode_body_helper(self) -> None:
        text, spec = rt.decode_body(REAL_FEIQ_RICH)
        self.assertEqual(text, "你是谁")
        self.assertIsNotNone(spec)

        text, spec = rt.decode_body("纯文本")
        self.assertEqual(text, "纯文本")
        self.assertIsNone(spec)

        self.assertEqual(rt.decode_body(""), ("", None))


class TestMessageModel(unittest.TestCase):
    def test_rich_runs_are_built_lazily_and_cached(self) -> None:
        msg = Message(peer_ip="10.0.0.1", text="你是谁", rich_source=REAL_FEIQ_RICH)
        self.assertEqual([r.text for r in msg.rich_runs], ["你是谁"])
        self.assertIs(msg.rich_runs, msg.rich_runs, "同一实例应复用缓存")
        self.assertIsNotNone(msg.rich_font())

    def test_plain_message_has_no_runs(self) -> None:
        msg = Message(peer_ip="10.0.0.1", text="hello")
        self.assertEqual(msg.rich_runs, [])
        self.assertIsNone(msg.rich_font())

    def test_preview_never_shows_markup(self) -> None:
        msg = Message(peer_ip="10.0.0.1", text=REAL_FEIQ_RICH, rich_source=REAL_FEIQ_RICH)
        self.assertEqual(msg.preview(), "你是谁")

    def test_preview_strips_markup_left_in_body(self) -> None:
        """正文里混进标记（比如从老库读出来的脏数据）也不能显示出来。"""
        msg = Message(peer_ip="10.0.0.1", text=REAL_FEIQ_RICH)
        self.assertEqual(msg.preview(), "你是谁")


class TestRender(unittest.TestCase):
    """UI 渲染：只测纯函数，不需要 Qt。"""

    BASE = "#222222"

    def test_markup_is_rendered_as_style_not_text(self) -> None:
        msg = Message(peer_ip="10.0.0.1", text="你是谁", rich_source=REAL_FEIQ_RICH)
        html = view.render_message(msg, base_color=self.BASE)
        self.assertNotIn("{/font", html)
        self.assertNotIn("8404992", html)
        self.assertIn("你是谁", html)
        self.assertIn("#004080", html)
        self.assertIn("微软雅黑", html)
        self.assertIn("12pt", html)

    def test_tag_characters_in_body_are_escaped(self) -> None:
        """富文本渲染不能让用户注入标签。"""
        msg = Message(peer_ip="10.0.0.1", text="<img src=x>", rich_source="")
        html = view.render_message(msg, base_color=self.BASE)
        self.assertNotIn("<img", html)
        self.assertIn("&lt;img", html)

    def test_black_colour_falls_back_to_bubble_colour(self) -> None:
        """颜色 0 视为"没设置"，否则深色主题下会渲染成看不见的黑字。"""
        spec = rt.parse_payload("-16 0 0 0 400 0 0 0 134 0 0 2 32 宋体 0")
        assert spec is not None
        css = view.spec_css(spec, base_color=self.BASE)
        self.assertIn(f"color:{self.BASE}", css)
        self.assertNotIn("#000000", css)

    def test_unset_colour_uses_bubble_colour(self) -> None:
        self.assertIn(f"color:{self.BASE}", view.render_text("纯文本", base_color=self.BASE))

    def test_underline_and_strikeout_use_tags(self) -> None:
        spec = rt.parse_payload("-16 0 0 0 400 0 1 1 134 0 0 2 32 宋体 0")
        assert spec is not None
        html = view.render_runs([rt.Run("字", spec)], base_color=self.BASE)
        self.assertIn("<u>", html)
        self.assertIn("<s>", html)

    def test_quotes_in_face_name_cannot_break_css(self) -> None:
        spec = rt.parse_payload("-16 0 0 0 400 0 0 0 134 0 0 2 32 A'B;color:red 0")
        assert spec is not None
        css = view.spec_css(spec, base_color=self.BASE)
        self.assertNotIn("'B", css)
        self.assertEqual(css.count("color:"), 1)


class TestHistoryRoundTrip(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.history = History(self.db_path)
        self.addCleanup(self.history.close)

    def test_rich_source_survives_roundtrip(self) -> None:
        spec = rt.first_font(REAL_FEIQ_RICH)
        assert spec is not None
        msg = Message(
            peer_ip="10.0.0.5",
            text=rt.strip_markup(REAL_FEIQ_RICH),
            direction=Direction.IN,
            kind=MessageKind.TEXT,
            state=MessageState.ACKED,
            rich_source=REAL_FEIQ_RICH,
            font_family=spec.family,
            font_size=round(spec.point_size),
            font_color=spec.qss_color,
        )
        self.history.add_message(msg)

        got = self.history.recent_messages("10.0.0.5")[-1]
        self.assertEqual(got.text, "你是谁")
        self.assertEqual(got.rich_source, REAL_FEIQ_RICH)
        self.assertEqual(got.font_family, "微软雅黑")
        self.assertEqual(got.font_size, 12)
        self.assertEqual(got.font_color, "#004080")
        self.assertEqual([r.text for r in got.rich_runs], ["你是谁"])

    def test_plain_message_stores_empty_rich(self) -> None:
        self.history.add_message(
            Message(peer_ip="10.0.0.6", text="hello", direction=Direction.OUT)
        )
        got = self.history.recent_messages("10.0.0.6")[-1]
        self.assertEqual(got.rich_source, "")
        self.assertEqual(got.rich_runs, [])

    def test_schema_version_matches_constant(self) -> None:
        """schema 版本号要跟 `history.SCHEMA_VERSION` 一致（别再写死）。"""
        from linx.store.history import SCHEMA_VERSION

        row = self.history._conn.execute(
            "SELECT value FROM meta WHERE key='schema'"
        ).fetchone()
        self.assertEqual(row["value"], str(SCHEMA_VERSION))


class TestSchemaMigration(unittest.TestCase):
    """老库（没有 ``rich`` 列）打开时必须自动补列，且不能丢数据。"""

    _OLD_SCHEMA = """
    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE messages (
        uid        TEXT PRIMARY KEY,
        peer_ip    TEXT NOT NULL,
        direction  TEXT NOT NULL,
        kind       TEXT NOT NULL,
        state      TEXT NOT NULL,
        body       TEXT NOT NULL DEFAULT '',
        packet_no  INTEGER NOT NULL DEFAULT 0,
        peer_name  TEXT NOT NULL DEFAULT '',
        peer_host  TEXT NOT NULL DEFAULT '',
        attachments TEXT NOT NULL DEFAULT '',
        font_family TEXT NOT NULL DEFAULT '',
        font_size  INTEGER NOT NULL DEFAULT 0,
        font_color TEXT NOT NULL DEFAULT '',
        ts         REAL NOT NULL
    );
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = os.path.join(self.tmp.name, "old.db")
        self._build_old_db()

    def _build_old_db(self) -> None:
        conn = sqlite3.connect(self.db_path)
        conn.executescript(self._OLD_SCHEMA)
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('schema', '1')"
        )
        conn.execute(
            "INSERT INTO messages(uid, peer_ip, direction, kind, state, body, ts)"
            " VALUES('u1', '10.0.0.9', 'in', 'text', 'acked', '老消息', 1.0)"
        )
        conn.commit()
        conn.close()

    def _columns(self) -> set[str]:
        conn = sqlite3.connect(self.db_path)
        try:
            return {r[1] for r in conn.execute("PRAGMA table_info(messages)")}
        finally:
            conn.close()

    def test_missing_column_is_added(self) -> None:
        self.assertNotIn("rich", self._columns())

        history = History(self.db_path)
        self.addCleanup(history.close)
        self.assertIn("rich", self._columns())

        self.assertIn("note", self._columns(), "§2.79：本地提示要存保存路径")

        row = history._conn.execute(
            "SELECT value FROM meta WHERE key='schema'"
        ).fetchone()
        from linx.store.history import SCHEMA_VERSION

        self.assertEqual(row["value"], str(SCHEMA_VERSION))

    def test_existing_rows_are_preserved_with_empty_rich(self) -> None:
        history = History(self.db_path)
        self.addCleanup(history.close)
        got = history.recent_messages("10.0.0.9")
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].text, "老消息")
        self.assertEqual(got[0].rich_source, "")
        self.assertEqual(got[0].rich_runs, [])

    def test_migration_is_idempotent(self) -> None:
        History(self.db_path).close()
        History(self.db_path).close()

        conn = sqlite3.connect(self.db_path)
        try:
            names = [r[1] for r in conn.execute("PRAGMA table_info(messages)")]
            version = conn.execute(
                "SELECT value FROM meta WHERE key='schema'"
            ).fetchone()[0]
        finally:
            conn.close()

        self.assertEqual(names.count("rich"), 1, "重复打开不能把列加两遍")
        self.assertEqual(names.count("note"), 1, "note 列同理（§2.79）")

        from linx.store.history import SCHEMA_VERSION

        self.assertEqual(version, str(SCHEMA_VERSION))


if __name__ == "__main__":
    unittest.main()
