"""``{/font;...;}`` —— 飞秋私有富文本标记。

飞秋（以及中文版飞鸽传书）允许用户给消息选字体 / 字号 / 颜色。
IPMSG Draft-9 只定义了"纯文本正文"这一种附加段，没有任何富文本设施，
所以这是客户端自己的私有约定，规范里查不到。

标记形状（真机样本，见 ``tests/test_richtext.py``）::

    你是谁\\r{/font;-16 0 0 0 400 0 0 0 134 0 0 2 32 微软雅黑 8404992;}

证据等级
========

**[RE] 生成侧形式**
    对 ``feiq.exe`` 做全二进制字节扫描：``{/font;`` 命中 **1 次**
    （文件偏移 10975908，是一段独立的 NUL 结尾 ASCII 串，周围全是
    GBK 中文串，如 ``(在线自动发送)`` / ``(机器人)`` / ``(多人发送)``）。
    同一次扫描里 ``<font=`` 命中 **0 次**。

    结论：飞秋只认 ``{/font;...;}`` 这一种写法。**不要**再引入
    ``<font=...>`` 之类的 HTML 变体 —— 那不存在。

**[RE→结构匹配] 字段语义**
    ``{/font;`` 之后是 15 个空格分隔的值：前 14 个与 Win32 ``LOGFONTW``
    的 14 个字段逐位对应，第 15 个是颜色（LOGFONT 没有颜色字段，
    所以追加在末尾）。样本值全部落在典型取值上，不是巧合::

        #    样本值      LOGFONT 字段        取值校验
        0    -16         lfHeight          负值=按字符高度，16 逻辑单位 ≈ 12pt@96dpi
        1     0          lfWidth           0 = 用字体自带比例
        2     0          lfEscapement      0 = 不倾斜
        3     0          lfOrientation     0
        4     400        lfWeight          400 = FW_NORMAL
        5     0          lfItalic          未启用
        6     0          lfUnderline       未启用
        7     0          lfStrikeOut       未启用
        8     134        lfCharSet         134 = GB2312_CHARSET（中文 Windows 标准值）
        9     0          lfOutPrecision    0 = OUT_DEFAULT_PRECIS
        10    0          lfClipPrecision   0 = CLIP_DEFAULT_PRECIS
        11    2          lfQuality         2 = PROOF_QUALITY
        12    32         lfPitchAndFamily   0x20 = FF_SWISS（"微软雅黑"属黑体系）
        13    微软雅黑    lfFaceName        字体名
        14    8404992    （附加）            COLORREF 0x00804000 → RGB(0,64,128)

**[INFER] 修饰方向**
    标记**修饰它前面的那段正文**，而不是后面的。依据是样本里
    正文在标记之前、且两者之间被插入了一个 ``\\r``：

    * 真机三例全是 ``正文 + \\r + 标记``（``你是谁`` / ``haha`` / ``.``），
      没有一个反例；
    * 那个 ``\\r`` 只在"正文—标记"之间出现，是**分隔符**不是用户换行；
      对不认识这个标记的客户端（比如我们自己）来说，它正好让原始标记
      掉到下一行、不至于糊在正文里 —— 这是典型的优雅降级写法。

    这条是推断，反过来（修饰后面）在单标记样本下无法区分，所以实现上
    做了两条**都能安全通过**的处理：默认按"修饰前面"，同时给
    "整条消息以标记开头"的写法留了兜底（见 ``split_runs``）。
    真机判定实验见 ``tools/font_probe.py``。

**[INFER] 颜色字节序**
    ``8404992`` = ``0x00804000`` 按 Win32 COLORREF（``0x00BBGGRR``）解释
    得 RGB(0,64,128)。同一个结构体既然是 LOGFONT 风格，颜色按 COLORREF
    读是最自然的。若将来发现反了，只需改 :meth:`FontSpec.rgb` 一处。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Iterator, Optional

#: 标记前缀 / 后缀
MARKER_PREFIX = "{/font;"
MARKER_SUFFIX = ";}"

#: 完整标记。载荷里不允许出现花括号，避免跨越两个标记吞掉中间正文。
_MARKER_RE = re.compile(r"\{/font;([^{}]*);\}")

#: 记录侧换算用的参考 DPI。真机样本是 -16（16px），按 96 DPI 即 12pt。
REFERENCE_DPI = 96

#: 本模块期望的字段个数（14 个 LOGFONT + 1 个颜色）
FIELD_COUNT = 15

#: 粗体判定阈值。GDI 里 400=FW_NORMAL、700=FW_BOLD，取 600 做分界。
BOLD_THRESHOLD = 600


def _to_int(raw: str) -> int:
    """十进制优先，失败再按十六进制解析（兼容 ``0x...`` 写法）。"""
    text = raw.strip()
    try:
        return int(text, 10)
    except ValueError:
        return int(text, 16)


@dataclass(frozen=True)
class FontSpec:
    """一条 ``{/font;...;}`` 标记所描述的字体。"""

    height: int = 0
    """``lfHeight``。负数表示按**字符高度**取（16 逻辑单位 ≈ 12pt@96dpi）。"""

    width: int = 0
    escapement: int = 0
    orientation: int = 0
    weight: int = 400
    italic: bool = False
    underline: bool = False
    strikeout: bool = False
    charset: int = 0
    out_precision: int = 0
    clip_precision: int = 0
    quality: int = 0
    pitch_and_family: int = 0
    family: str = ""
    color: int = 0
    """Win32 COLORREF（``0x00BBGGRR``）。"""

    # ------------------------------------------------------------------
    # 派生值
    # ------------------------------------------------------------------

    @property
    def point_size(self) -> float:
        """磅值。按 :data:`REFERENCE_DPI` 换算，``height`` 为 0 时返回 0。"""
        if not self.height:
            return 0.0
        return abs(self.height) * 72.0 / REFERENCE_DPI

    @property
    def pixel_size(self) -> int:
        """逻辑单位高度（取绝对值）。"""
        return abs(self.height)

    @property
    def bold(self) -> bool:
        return self.weight >= BOLD_THRESHOLD

    @property
    def rgb(self) -> tuple[int, int, int]:
        """按 COLORREF（``0x00BBGGRR``）拆成 ``(r, g, b)``。"""
        value = self.color & 0xFFFFFF
        return (value & 0xFF, (value >> 8) & 0xFF, (value >> 16) & 0xFF)

    @property
    def qss_color(self) -> str:
        """``#rrggbb`` 形式，便于直接喂给 Qt 样式表 / 富文本。"""
        r, g, b = self.rgb
        return f"#{r:02x}{g:02x}{b:02x}"

    def has_color(self) -> bool:
        """颜色是否为"非零"（0 即黑色，视为没设置）。"""
        return bool(self.color & 0xFFFFFF)

    # ------------------------------------------------------------------

    def to_payload(self) -> str:
        """还原成 ``{/font;`` 之后的载荷（用于构造 / 判定实验）。"""
        return (
            f"{self.height} {self.width} {self.escapement} {self.orientation} "
            f"{self.weight} {int(self.italic)} {int(self.underline)} "
            f"{int(self.strikeout)} {self.charset} {self.out_precision} "
            f"{self.clip_precision} {self.quality} {self.pitch_and_family} "
            f"{self.family} {self.color}"
        )

    def to_marker(self) -> str:
        """还原成完整的 ``{/font;...;}`` 标记文本。"""
        return f"{MARKER_PREFIX}{self.to_payload()}{MARKER_SUFFIX}"

    def with_style(
        self,
        *,
        weight: Optional[int] = None,
        italic: Optional[bool] = None,
        color: Optional[int] = None,
        height: Optional[int] = None,
        family: Optional[str] = None,
    ) -> "FontSpec":
        """派生一个新的 :class:`FontSpec`（判定实验里用来逐个改字段）。"""
        changes: dict[str, object] = {}
        if weight is not None:
            changes["weight"] = weight
        if italic is not None:
            changes["italic"] = italic
        if color is not None:
            changes["color"] = color
        if height is not None:
            changes["height"] = height
        if family is not None:
            changes["family"] = family
        return replace(self, **changes)


def parse_payload(payload: str) -> Optional[FontSpec]:
    """解析 ``{/font;`` 与 ``;}`` 之间的载荷；不合法返回 ``None``。

    宽进：前 13 个字段必须是整数，第 14 个（字体名）允许含空格 —— 因为
    ``Microsoft YaHei UI`` 这类名字里确实带空格，所以按"最后一个字段是
    颜色，中间全是字体名"来切，而不是硬取第 14 个 token。
    """
    parts = payload.split()
    if len(parts) < FIELD_COUNT:
        return None
    try:
        numbers = [_to_int(p) for p in parts[:13]]
        color = _to_int(parts[-1])
    except ValueError:
        return None
    family = " ".join(parts[13:-1])
    return FontSpec(
        height=numbers[0],
        width=numbers[1],
        escapement=numbers[2],
        orientation=numbers[3],
        weight=numbers[4],
        italic=bool(numbers[5]),
        underline=bool(numbers[6]),
        strikeout=bool(numbers[7]),
        charset=numbers[8],
        out_precision=numbers[9],
        clip_precision=numbers[10],
        quality=numbers[11],
        pitch_and_family=numbers[12],
        family=family,
        color=color,
    )


@dataclass(frozen=True)
class Marker:
    """正文里出现的一处标记及其位置。"""

    start: int
    """标记首字符在正文中的下标。"""

    end: int
    """标记之后一个字符的下标。"""

    spec: FontSpec

    def span(self) -> tuple[int, int]:
        return (self.start, self.end)


@dataclass(frozen=True)
class Run:
    """一段同样式正文。"""

    text: str
    spec: Optional[FontSpec] = None
    """:``None`` 表示按接收端默认样式渲染。"""


def iter_markers(text: str) -> Iterator[Marker]:
    """按出现顺序产出正文里的全部标记。"""
    for m in _MARKER_RE.finditer(text):
        spec = parse_payload(m.group(1))
        if spec is not None:
            yield Marker(start=m.start(), end=m.end(), spec=spec)


def find_markers(text: str) -> list[Marker]:
    return list(iter_markers(text))


def _trim_separator(segment: str) -> str:
    """去掉飞秋插在"正文—标记"之间的那一个分隔换行。

    只吃**一个** ``\\r`` / ``\\n`` / ``\\r\\n``：真的连打两个回车时，
    第二个会被保留，用户手打的空行不会丢。
    """
    if segment.endswith("\r\n"):
        return segment[:-2]
    if segment and segment[-1] in "\r\n":
        return segment[:-1]
    return segment


def split_runs(text: str) -> list[Run]:
    """把带标记的正文切成若干 :class:`Run`。

    规则（见模块开头"[INFER] 修饰方向"）：

    1. 没有标记 ⇒ 单段、默认样式；
    2. 有标记 ⇒ 每个标记修饰**它前面**那一段（从上一个标记之后到它之前）；
       最后一个标记之后若还有正文，按默认样式；
    3. 兜底：整条消息以标记开头（第一个标记之前只有空白）时，
       该标记修饰**它后面**的全部内容 —— 兼容"前置标记"写法。

    标记本身永远不出现在返回的文本里，所以调用方拿到的就是干净正文。
    """
    if not text:
        return []

    markers = find_markers(text)
    if not markers:
        return [Run(text)]

    runs: list[Run] = []
    cursor = 0
    for marker in markers:
        segment = _trim_separator(text[cursor:marker.start])
        if segment:
            runs.append(Run(segment, marker.spec))
        cursor = marker.end

    tail = text[cursor:]
    if tail:
        runs.append(Run(tail, None))

    if len(markers) == 1 and tail and not text[: markers[0].start].strip():
        # 前置标记写法：{/font;...;}正文
        return [Run(tail, markers[0].spec)]

    return runs


def strip_markup(text: str) -> str:
    """去掉标记（连同分隔换行）后的纯文本。

    用 :func:`split_runs` 实现，保证"显示文本"与"显示样式"永远来自
    同一套切分逻辑，不会出现两边不一致。
    """
    return "".join(run.text for run in split_runs(text))


def first_font(text: str) -> Optional[FontSpec]:
    """取正文里第一个标记的字体；没有标记返回 ``None``。

    用于填 :class:`~linx.model.message.Message` 的 ``font_*`` 三个字段
    和数据库里对应的列 —— 整条消息绝大多数情况只有一个标记。
    """
    for marker in iter_markers(text):
        return marker.spec
    return None


def has_markup(text: str) -> bool:
    """正文里是否含可识别的富文本标记。"""
    return next(iter_markers(text), None) is not None


def decode_body(raw: str) -> tuple[str, Optional[FontSpec]]:
    """收消息用的一步到位接口：``(纯文本, 首个字体规格)``。"""
    if not raw:
        return "", None
    spec = first_font(raw)
    if spec is None:
        return raw, None
    return strip_markup(raw), spec
