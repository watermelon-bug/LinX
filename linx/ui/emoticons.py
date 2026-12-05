"""表情符号。

表情在报文里就是**一串 ASCII 码**：``/:)`` 是微笑、``/:rose`` 是玫瑰、
``/;gift`` 是礼物……收端按码换成自己的位图。所以"和原版互发表情"的关键
**不是我们把它显示成什么图，而是报文里那串码对不对**：

* :data:`FEIQ_FACES` 是 96 条内置表情的**权威表**（名字、报文码、我们这边
  显示用的 emoji）。表是从原版 exe 里读出来的（``tools/_dump_faces.py``），
  不是猜的。1.9.38 及以前我们按中文 IM 的通行约定发 ``#(微笑)``，原版一个
  都不认 —— 这就是"表情对不上"的根因（§2.189）。
* 顺序 **== 原版面板的排列顺序**（第 1 格「微笑」…… 第 96 格「爱情」）。
  出处是 exe 里那张指针数组，不是"扫文件的先后"（§2.191）。
* 前缀有 ``/:`` 与 ``/;`` **两种**（``/;gift`` ``/;weak`` ``/;!`` ``/!!!``
  ``/<rotate>``），逐条照抄，**不要统一**。
* 显示层用 Unicode emoji：原版位图有版权，不复用；对方看到什么不重要，
  重要的是我们发出去的码对方认。

``#(代号)`` 仍然认（那是老版本我们自己发的写法，历史记录里全是它），
但它**不是原版语法**，只作本地兼容；新消息一律发码。

**自定义表情**——用户自己加的图片，走 ``CustomFace`` 目录（与原版落盘位置
一致），发送时按**内嵌图片**走（和截图同一条路）；见文件后半。

**分组**（2013 版新增功能，见文件末尾 :class:`EmoticonStore`）：表情面板
顶部有一排组标签，可以新增 / 重命名 / 删除 / 上下移动组、往组里导入整个
目录的表情、把组或全部分组导出到目录。默认表情组不可删除、不可改名。
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Iterable, Optional, Sequence
from urllib.parse import quote
from ..i18n import tr

# --------------------------------------------------------------------------
# 内置表情：名字 / 报文码 / 显示用 emoji
# --------------------------------------------------------------------------
# ★ 这张表是**取证**来的，不是凭印象写的：``tools/_dump_faces.py`` 从原版
#   程序里解出「名字 + 码」共 96 组。报文码错一个字符，对面收到的就是一片
#   纯文本（"表情对不上"就是这么做出来的，§2.189）。
#
# ★★ **存放顺序是倒的**：资源里这张表从面板最后一格往前存 —— 下面第 0 条
#   「爱情」是面板第 96 格，最后一条「微笑」才是面板第 1 格。真正的面板
#   顺序由 :data:`FEIQ_FACES` 翻回来（§2.191）。
#   **别按"文件偏移顺序"直接当面板顺序** —— 1.9.39 就是这么错的。
#
#   末列 emoji 只影响**我们自己屏幕上**的样子（原版位图有版权，不复用）；
#   需要改显示效果时改它，**不要动第二列的码**。

_FACES_AS_STORED: tuple[tuple[str, str, str], ...] = (
    ("爱情", "/:love", "💑"),
    ("OK", "/:sayok", "👌"),
    ("NO", "/:sayno", "🙅"),
    ("爱你", "/:aini", "💖"),
    ("差劲", "/:chajin", "👎"),
    ("拳头", "/:quantou", "👊"),
    ("勾引", "/:cajole", "😏"),
    ("抱拳", "/:baoquan", "🙏"),
    ("胜利", "/:shl", "✌️"),
    ("握手", "/:share", "🤝"),
    ("弱", "/;weak", "😞"),
    ("强", "/:strong", "💪"),
    ("拥抱", "/:hug", "🤗"),
    ("礼物", "/;gift", "🎁"),
    ("太阳", "/:sun", "☀️"),
    ("月亮", "/:moon", "🌙"),
    ("抠火", "/:oh", "😠"),
    ("便便", "/:shit", "💩"),
    ("瓢虫", "/:piaocon", "🐞"),
    ("足球", "/:footb", "⚽"),
    ("刀", "/:dao", "🔪"),
    ("炸弹", "/:bomb", "💣"),
    ("闪电", "/:shd", "⚡"),
    ("蛋糕", "/:cake", "🎂"),
    ("心碎", "/:break", "💔"),
    ("爱心", "/:heart", "❤️"),
    ("示爱", "/:kiss", "💗"),
    ("凋谢", "/:fade", "🥀"),
    ("玫瑰", "/:rose", "🌹"),
    ("猪头", "/:pig", "🐷"),
    ("饭", "/:eat", "🍚"),
    ("咖啡", "/:coffee", "☕"),
    ("跳", "/:jump", "🕺"),
    ("乒乓", "/:pingpong", "🏓"),
    ("篮球", "/:basketball", "🏀"),
    ("啤酒", "/:bj", "🍺"),
    ("西瓜", "/:xig", "🍉"),
    ("菜刀", "/:caidao", "🗡️"),
    ("可怜", "/:kelin", "🥺"),
    ("吓", "/:xiaren", "😱"),
    ("亲亲", "/:qinqin", "😙"),
    ("阴险", "/:yinxian", "😈"),
    ("快哭了", "/:kcry", "🥲"),
    ("委屈", "/:chagrin", "😢"),
    ("鄙视", "/:snooty", "😒"),
    ("哈欠", "/:yawn", "🥱"),
    ("右哼哼", "/:rhenhen", "😤"),
    ("左哼哼", "/:lhenhen", "😝"),
    ("发抖", "/:shake", "😰"),
    ("坏笑", "/:huaixiao", "😼"),
    ("糗大了", "/:cdale", "😅"),
    ("鼓掌", "/:applause", "👏"),
    ("抠鼻", "/:knose", "🤧"),
    ("擦汗", "/:csweat", "😓"),
    ("再见", "/:bye", "👋"),
    ("敲打", "/:xx", "🔨"),
    ("骷髅", "/!!!", "💀"),
    ("衰", "/;!", "😩"),
    ("折磨", "/:8", "😖"),
    ("晕", "/;@", "😵"),
    ("嘘...", "/;x", "🤫"),
    ("疑问", "/;?", "❓"),
    ("咒骂", "/:-S", "🤬"),
    ("奋斗", "/;fd", "🏃"),
    ("飞吻", "/:fw", "😘"),
    ("大兵", "/;bin", "🪖"),
    ("憨笑", "/:>", "😁"),
    ("流汗", "/:L", "💦"),
    ("惊恐", "/:!", "😨"),
    ("困", "/|-)", "😴"),
    ("饥饿", "/:g", "🍽️"),
    ("傲慢", "/;o", "😌"),
    ("白眼", "/;d", "🙄"),
    ("可爱", "/;-D", "😊"),
    ("偷笑", "/;P", "🤭"),
    ("吐", "/:T", "🤮"),
    ("抓狂", "/:Q", "😫"),
    ("冷汗", "/:lenhan", "🥶"),
    ("酷", "/:+", "🕶️"),
    ("难过", "/:(", "🙁"),
    ("转圈", "/<rotate>", "🌀"),
    ("惊讶", "/:O", "😲"),
    ("呲牙", "/:D", "😃"),
    ("调皮", "/:P", "😜"),
    ("发怒", "/:@", "😡"),
    ("尴尬", "/:-|", "😬"),
    ("大哭", "/:'(", "😭"),
    ("困", "/:Z", "😪"),
    ("闭嘴", "/:X", "🤐"),
    ("害羞", "/:$", "😳"),
    ("流泪", "/:<", "😢"),
    ("得意", "/8-)", "😎"),
    ("发呆", "/:|", "😑"),
    ("色", "/:*", "😍"),
    ("撇嘴", "/:~", "😕"),
    ("微笑", "/:)", "🙂"),
)

#: **面板顺序**的 96 条内置表情（第 0 条 = 面板第 1 格「微笑」）。
#:
#: 顺序的出处不是"文件偏移"，是 exe 里那张**指针数组**（VA `0xc1cbe8`，97 项：
#: 前 96 项指向「名字 码」，末项 `/<V>` 是结束标记）—— 那才是面板遍历的顺序。
#: 取证见 `tools/_dump_faces.py` 的 `panel_order()`；别凭"扫文件的先后"下结论。
# ★ 1.9.77（§2.235）：**显示名走 tr()，报文码与 emoji 一个字节都不动**。
#   表情在报文里是 ASCII 码（`/:)`），名字纯属界面 —— 翻了不影响互操作。
#   放在这一层统一映射，比逐行改 96 条元组稳（也不会碰到码和 emoji）。
# ★★ 1.9.79（§2.238）：**不能在这里调 tr()** —— 模块级求值发生在
#   `set_language()` 之前（语言来自 settings.json，要等 LinxApp 构造才设置），
#   表会被永久冻结成中文。这里保留中文原文，**显示时**再 `tr()`（见 emoticon_menu）。
FEIQ_FACES: tuple[tuple[str, str, str], ...] = tuple(reversed(_FACES_AS_STORED))

#: 报文码 -> 显示用 emoji
FACE_CODE_TO_EMOJI: dict[str, str] = {code: emoji for _n, code, emoji in FEIQ_FACES}

#: 报文码 -> 中文名（面板 tooltip、日志排查用）
FACE_CODE_TO_NAME: dict[str, str] = {code: name for name, code, _e in FEIQ_FACES}

#: 中文名 -> 报文码（历史消息里 ``#(微笑)`` 要换成同一张位图，靠它反查）
FACE_NAME_TO_CODE: dict[str, str] = {name: code for name, code, _e in FEIQ_FACES}

# --------------------------------------------------------------------------
# 内置表情位图（§2.192）
# --------------------------------------------------------------------------
# ★ 原版表情**不是字符，是位图**：``feiq.exe`` 的 ``RT_GIF`` 资源里有 96 张
#   24×24 的 GIF（其中 81 张多帧，面板上会动）。1.9.41 及以前我们用 Unicode
#   emoji 模拟，用户的原话是「小一圈还显得那么丑」—— 字形、笔画、留白、
#   动态全都对不上，这条路无论怎么调参都不可能一致。
#
#   现在改用同一批位图：``linx/assets/faces/face_001.gif`` … ``face_096.gif``，
#   **下标 == FEIQ_FACES 下标**（资源 ID 451…546 升序就是面板顺序）。
#   资源由 ``tools/extract_faces.py`` 从原版 exe 抽出，可复现。
#
#   授权口径：用户 2026-11-25 明确选择"用原版 GIF，只限表情"，范围仅这 96 张；
#   界面图标不在此列（README §2.34 其余决定不变）。

#: 表情位图边长（原版就是 24×24，别改 —— 改了就和原版错位）
FACE_PX = 24

_FACE_DIR: Optional[str] = None
_FACE_DIR_PROBED = False


def face_dir() -> Optional[str]:
    """``linx/assets/faces``；兼容 PyInstaller 打包后的 ``sys._MEIPASS``。

    取不到返回 None（资源没带上的情况），调用方回退到 emoji 字形 ——
    缺资源只该"样子退步"，不该让聊天区画不出来。
    """
    global _FACE_DIR, _FACE_DIR_PROBED
    if not _FACE_DIR_PROBED:
        _FACE_DIR_PROBED = True
        candidates = []
        base = getattr(sys, "_MEIPASS", None)
        if base:
            candidates.append(os.path.join(base, "linx", "assets", "faces"))
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        candidates.append(os.path.join(here, "assets", "faces"))
        for path in candidates:
            if os.path.isdir(path):
                _FACE_DIR = path
                break
    return _FACE_DIR


def reset_face_dir() -> None:  # pragma: no cover - 测试辅助
    """丢弃缓存的资源目录（测试里改 ``sys._MEIPASS`` 之后要调一次）。"""
    global _FACE_DIR, _FACE_DIR_PROBED
    _FACE_DIR = None
    _FACE_DIR_PROBED = False


def face_file(index: int) -> str:
    """第 ``index`` 张内置表情的绝对路径（**1 起**）；没有资源返回空串。"""
    if index < 1 or index > len(FEIQ_FACES):
        return ""
    directory = face_dir()
    if not directory:
        return ""
    path = os.path.join(directory, f"face_{index:03d}.gif")
    return path if os.path.isfile(path) else ""


def face_for_code(code: str) -> str:
    """报文码 -> 位图绝对路径；不认识或没资源返回空串。"""
    index = FACE_INDEX.get(code)
    return face_file(index) if index else ""


#: 报文码 -> 位图序号（1 起），顺序即面板顺序
FACE_INDEX: dict[str, int] = {
    code: position for position, (_n, code, _e) in enumerate(FEIQ_FACES, start=1)
}


def _file_url(path: str) -> str:
    """本地路径 -> 富文本能加载的 ``file:///`` URL（要不要 Qt 都能拼）。"""
    return "file:///" + quote(path.replace("\\", "/"), safe="/:")


# --------------------------------------------------------------------------
# 旧写法 ``#(代号)`` -> emoji（**仅本地兼容**，原版不认这个语法）
# --------------------------------------------------------------------------
# 1.9.38 及以前我们把表情发成 ``#(微笑)``，历史记录里存的也是它 —— 这条
# 路径不能删，否则老消息会变成一堆 "#(微笑)" 文本。但**新消息一律发码**。
#
# 代号取自中文 IM 的通行约定，未与原版逐条对齐；未命中的代号会原样保留，
# 因此这份表的不完整不会造成消息损坏。

LEGACY_CODE_TO_EMOJI: dict[str, str] = {
    "微笑": "🙂", "咧嘴": "😀", "大笑": "😄", "憨笑": "😁", "开心": "😊",
    "偷笑": "🤭", "调皮": "😜", "吐舌": "😛", "色": "😍", "花痴": "😍",
    "飞吻": "😘", "亲亲": "😙", "酷": "😎", "得意": "😏", "害羞": "😳",
    "脸红": "😊", "发呆": "😐", "疑惑": "🤔", "思考": "🤔", "晕": "😵",
    "困": "😴", "睡觉": "😴", "哭": "😢", "大哭": "😭", "委屈": "🥺",
    "可怜": "🥺", "悲伤": "😔", "沮丧": "😞", "冷汗": "😅", "尴尬": "😅",
    "流汗": "😓", "汗": "😓", "抓狂": "😫", "怒": "😠", "发火": "😡",
    "咒骂": "🤬", "讨厌": "😒", "白眼": "🙄", "鄙视": "😒", "抠鼻": "😏",
    "惊讶": "😲", "吃惊": "😱", "害怕": "😨", "恐惧": "😱", "鬼脸": "👻",
    "恶魔": "😈", "天使": "😇", "骷髅": "💀", "猪": "🐷", "狗": "🐶",
    "猫": "🐱", "兔子": "🐰", "熊猫": "🐼", "老虎": "🐯", "狮子": "🦁",
    "牛": "🐮", "猴子": "🐵", "鸡": "🐔", "企鹅": "🐧", "鱼": "🐟",
    "玫瑰": "🌹", "花": "🌸", "凋谢": "🥀", "向日葵": "🌻", "四叶草": "🍀",
    "太阳": "☀️", "月亮": "🌙", "星星": "⭐", "闪电": "⚡", "下雨": "🌧️",
    "雪": "❄️", "彩虹": "🌈", "火": "🔥", "心": "❤️", "爱心": "❤️",
    "心碎": "💔", "抱抱": "🤗", "握手": "🤝", "鼓掌": "👏", "赞": "👍",
    "踩": "👎", "ok": "👌", "胜利": "✌️", "加油": "💪", "祈祷": "🙏",
    "礼物": "🎁", "蛋糕": "🎂", "咖啡": "☕", "啤酒": "🍺", "干杯": "🍻",
    "苹果": "🍎", "西瓜": "🍉", "饭": "🍚", "面条": "🍜", "药": "💊",
    "时钟": "🕐", "闹钟": "⏰", "灯泡": "💡", "钱": "💰", "红包": "🧧",
    "车": "🚗", "飞机": "✈️", "房子": "🏠", "电脑": "💻", "手机": "📱",
    "邮件": "📧", "电话": "📞", "相机": "📷", "音乐": "🎵", "书": "📖",
    "剪刀": "✂️", "锤子": "🔨", "钥匙": "🔑", "锁": "🔒", "炸弹": "💣",
    "刀": "🔪", "枪": "🔫", "药丸": "💊", "大便": "💩", "幽灵": "👻",
    "骷髅头": "💀", "机器人": "🤖", "外星人": "👽", "小丑": "🤡",
    "蒙面": "🥷", "侦探": "🕵️", "农民": "🧑‍🌾", "厨师": "🧑‍🍳",
    "医生": "🧑‍⚕️", "学生": "🧑‍🎓", "老师": "🧑‍🏫", "警察": "👮",
    "1_": "👍", "2_": "👎",
}

#: ``#(代号)`` 能查到的全部映射。内置表情的名字覆盖旧表里的同名条目
#: （单一事实来源在 :data:`FEIQ_FACES`，别在两处写同一个名字）。
CODE_TO_EMOJI: dict[str, str] = {
    **LEGACY_CODE_TO_EMOJI,
    **{name: emoji for name, _code, emoji in FEIQ_FACES},
}

#: 常用 ASCII 颜文字 -> emoji（本地增强：手写 ``:)`` 也显示成笑脸）
ASCII_TO_EMOJI: dict[str, str] = {
    ":)": "🙂", ":-)": "🙂", "=)": "🙂",
    ":D": "😀", ":-D": "😀",
    ";)": "😉", ";-)": "😉",
    ":(": "🙁", ":-(": "🙁",
    ":'(": "😢", ":'-(": "😢",
    ":P": "😛", ":-P": "😛", ":p": "😛",
    ":O": "😮", ":-O": "😮",
    ":|": "😐", ":-|": "😐",
    ":@": "😡", ":-@": "😡",
    "8)": "😎", "B)": "😎",
    "<3": "❤️", "</3": "💔",
    "^_^": "😊", "T_T": "😭", ">_<": "😖", "-_-": "😑", "o_O": "😕",
}

#: ``#(代号)`` 的完整语法。代号允许中文、字母、数字与下划线。
#: 组名 ``code`` 是给 :func:`render` 的合成正则用的（三选一，不能靠组号取）。
_CODE_PATTERN = re.compile(r"#\((?P<code>[^)\s]{1,16})\)")

#: ASCII 颜文字的正则。按长度倒序拼接，保证 ``:-)`` 不会被 ``:)`` 抢先匹配。
_ASCII_PATTERN = re.compile(
    "|".join(re.escape(k) for k in sorted(ASCII_TO_EMOJI, key=len, reverse=True))
)


def _build_face_pattern() -> re.Pattern[str]:
    """把 96 个报文码拼成一条正则。

    两个必须注意的点（都是踩过的）：

    * **按码长倒序**：``/:'(``（大哭）不能被 ``/:(``（难过）抢走前三个字符；
    * **字母/数字结尾的码加后向断言**：``/:g``（饥饿）不该把 ``/:good``
      吃掉两个字符变成"🍽️ood"。以符号结尾的码（``/:)`` ``/:(`` ``/!!!``）
      不加断言 —— 后面跟什么都正常。
    """
    parts: list[str] = []
    for _name, code, _emoji in sorted(FEIQ_FACES, key=lambda item: -len(item[1])):
        tail = "(?![0-9A-Za-z])" if code[-1:].isalnum() else ""
        parts.append(re.escape(code) + tail)
    return re.compile("|".join(parts))


_FACE_PATTERN = _build_face_pattern()


@dataclass(frozen=True)
class Emoticon:
    """菜单里的一项表情。

    三种形态：

    * **码表情**（``token='/:)'``）—— 插进输入框的是这串 ASCII 码，发出去
      原版才认；我们屏幕上画的是 :attr:`gif` 那张位图。
    * **图片表情**（``face`` 是用户自己加的图）—— 点一下直接以内嵌图片发出。
    * 位图缺失时（资源没打进去）退回 :attr:`emoji` 字形，只是样子退步。
    """

    token: str
    """插入输入框的文本：码表情是报文码，图片表情是图片路径"""

    emoji: str
    label: str = ""
    face: str = ""
    """图片表情（用户自己的图）的绝对路径；空串表示这是码表情"""

    gif: str = ""
    """码表情对应的**内置位图**绝对路径（``linx/assets/faces/*.gif``）"""

    index: int = 0
    """在 :data:`FEIQ_FACES` 里的序号（1 起，0 = 非内置表情）"""

    @property
    def is_face(self) -> bool:
        return bool(self.face)

    @property
    def has_image(self) -> bool:
        """面板上能不能显示成图（内置位图或用户自定义图）。"""
        return bool(self.gif or self.face)

    def display(self) -> str:
        """取不到图片时按钮上显示的兜底文字。"""
        return self.emoji or os.path.basename(self.face) or self.label


def builtin_emoticons(limit: Optional[int] = None) -> list[Emoticon]:
    """内置表情（96 项，**顺序 == 原版面板**）。``token`` 就是报文码。"""
    items = [
        Emoticon(
            token=code,
            emoji=emoji,
            label=tr(name),
            gif=face_file(position),
            index=position,
        )
        for position, (name, code, emoji) in enumerate(FEIQ_FACES, start=1)
    ]
    return items[:limit] if limit else items


def emoticon_menu(limit: Optional[int] = None) -> list[Emoticon]:
    """返回表情面板要展示的列表（默认组的内容）。"""
    return builtin_emoticons(limit)


def replace_face_codes(text: str) -> str:
    """把**报文码**（``/:)`` ``/;gift`` ``/!!!`` …）替换成 emoji 字形。

    ⚠️ 这是**纯文本**降级路径（通知气泡、日志、不支持富文本的地方用）。
    聊天区走的是 :func:`render`，那里输出的是位图 ``<img>``。
    """
    if "/" not in text:  # 绝大多数消息里没有，省掉一次正则
        return text
    return _FACE_PATTERN.sub(
        lambda m: FACE_CODE_TO_EMOJI.get(m.group(0), m.group(0)), text
    )


def replace_codes(text: str, *, keep_unknown: bool = True) -> str:
    """把**旧写法** ``#(代号)`` 替换成 emoji 字形（原版不认这个语法）。

    :param keep_unknown: 未知代号是否原样保留（True 时不会吞掉用户输入）
    """

    def _sub(m: re.Match[str]) -> str:
        code = m.group(1)
        emoji = CODE_TO_EMOJI.get(code)
        if emoji is not None:
            return emoji
        emoji = CODE_TO_EMOJI.get(code.lower())
        if emoji is not None:
            return emoji
        return m.group(0) if keep_unknown else ""

    return _CODE_PATTERN.sub(_sub, text)


def replace_ascii(text: str) -> str:
    """把 ASCII 颜文字替换成 emoji 字形（纯文本降级路径）。"""
    return _ASCII_PATTERN.sub(lambda m: ASCII_TO_EMOJI[m.group(0)], text)


# --------------------------------------------------------------------------
# 富文本渲染（聊天区 / 聊天记录 / 输入框都用这一份）
# --------------------------------------------------------------------------

#: emoji 字符 -> 内置位图序号（颜文字想找对应位图时用，先到先得）
_EMOJI_TO_INDEX: dict[str, int] = {}
for _pos, (_n, _c, _emoji) in enumerate(FEIQ_FACES, start=1):
    _EMOJI_TO_INDEX.setdefault(_emoji, _pos)
del _pos, _n, _c, _emoji

#: 一条正则管三种记号：**报文码 → 颜文字 → 旧代号**（顺序就是优先级）。
#:
#: 合成一条而不是分三遍，是因为"分词 + 逐段转义"必须在**同一遍**里做：
#: 先替换再整体转义会把 ``<img>`` 自己也转义掉，先转义又会毁掉 ``/:<`` ``<3``。
_RENDER_PATTERN = re.compile(
    "(?:{})|(?:{})|{}".format(
        _FACE_PATTERN.pattern,
        _ASCII_PATTERN.pattern,
        _CODE_PATTERN.pattern,
    )
)


def _face_image_html(position: int) -> str:
    """第 ``position`` 张位图的 ``<img>``；资源缺失时退回 emoji 字形。"""
    if not 1 <= position <= len(FEIQ_FACES):
        return ""
    name, _code, emoji = FEIQ_FACES[position - 1]
    path = face_file(position)
    if not path:
        return escape_html(emoji)
    return (
        f'<img src="{_file_url(path)}" width="{FACE_PX}" height="{FACE_PX}"'
        f' alt="{escape_html(name)}">'
    )


def _legacy_html(name: str) -> str:
    """``#(代号)`` -> 位图（老消息里的 ``#(微笑)`` 要画成和 ``/:)`` 一样的图）。"""
    code = FACE_NAME_TO_CODE.get(name) or FACE_NAME_TO_CODE.get(name.lower())
    position = FACE_INDEX.get(code) if code else None
    if position:
        return _face_image_html(position)
    emoji = CODE_TO_EMOJI.get(name) or CODE_TO_EMOJI.get(name.lower())
    return escape_html(emoji) if emoji else escape_html(f"#({name})")


def _ascii_html(token: str) -> str:
    """ASCII 颜文字 -> 位图（能对上号就用同一张图，对不上退回字形）。"""
    emoji = ASCII_TO_EMOJI.get(token, "")
    position = _EMOJI_TO_INDEX.get(emoji) if emoji else None
    if position:
        return _face_image_html(position)
    return escape_html(emoji or token)


def render(text: str) -> str:
    """消息渲染入口：把三种写法换成**位图**，其余做 HTML 转义。

    返回**富文本 HTML**，交给支持 Qt 富文本的控件（QLabel / QTextBrowser）。
    正文必须转义 —— 否则用户发 ``<img src=...>`` 就能往我们窗口里注入内容。

    实现是**一遍分词**，不是"替换三遍再转义"：逐个匹配报文码 / 颜文字 /
    ``#(代号)``，匹配之间的**原文片段**先转义、记号本身换成 ``<img>``。
    这样既保住了 ``/:<`` ``/:>`` ``/<rotate>`` ``<3`` 这些带尖括号的码
    （转义会毁掉它们），也不会把生成的 ``<img>`` 当成用户输入转义掉。

    三条顺序坑仍然有效（§2.189）：

    1. **码先于颜文字**——``/:)`` 里的 ``:)`` 否则会被颜文字抢走，只剩一个 ``/``；
    2. **长码先于短码**——``/:'(`` 不能被 ``/:(`` 抢先（见 :func:`_build_face_pattern`）；
    3. **``#(代号)`` 放最后**——它以 ``#`` 开头，和前面两类不会抢位置。

    位图缺失（资源没打包）时逐条退回 emoji 字形，不会画出空白。
    """
    out: list[str] = []
    pos = 0
    for match in _RENDER_PATTERN.finditer(text):
        if match.start() > pos:
            out.append(escape_html(text[pos:match.start()]))
        token = match.group(0)
        position = FACE_INDEX.get(token)
        if position:
            out.append(_face_image_html(position))
        elif token.startswith("#("):
            out.append(_legacy_html(match.group("code")))
        else:
            out.append(_ascii_html(token))
        pos = match.end()
    if pos < len(text):
        out.append(escape_html(text[pos:]))
    return "".join(out)


def escape_html(text: str) -> str:
    """转义 HTML 特殊字符。

    这一步不能省：否则用户发 ``<b>hi`` 会被聊天区当成标签解析，
    轻则排版错乱，重则被植入任意外链（``<img src=...>``）。
    """
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )


# --------------------------------------------------------------------------
# 自定义表情（对应飞秋的 CustomFace 目录）
# --------------------------------------------------------------------------


def custom_face_dir(data_root: Optional[str] = None) -> str:
    """自定义表情目录。与原版一致，放在数据目录下的 ``CustomFace``。"""
    from ..store.config import data_dir

    path = os.path.join(data_root or data_dir(), "CustomFace")
    os.makedirs(path, exist_ok=True)
    return path


def list_custom_faces(data_root: Optional[str] = None) -> list[str]:
    """列出用户自定义表情图片的绝对路径（按文件名排序）。"""
    folder = custom_face_dir(data_root)
    out: list[str] = []
    try:
        for name in sorted(os.listdir(folder)):
            if os.path.splitext(name)[1].lower() in FACE_EXTENSIONS:
                out.append(os.path.join(folder, name))
    except OSError:
        pass
    return out


#: 允许作为表情的图片扩展名。白名单而不是黑名单：
#: 表情目录会被当作资源扫描，不该让用户往里塞 .exe / .lnk 之类的东西。
FACE_EXTENSIONS = frozenset({".gif", ".png", ".jpg", ".jpeg", ".bmp", ".webp"})


def import_custom_faces(paths: Iterable[str], data_root: Optional[str] = None) -> int:
    """把图片复制进自定义表情目录，返回成功数量。

    对应飞秋"添加自定义表情"。同名文件会自动改名，不覆盖已有表情。

    ⚠️ 这是**只写**的老接口（复制进去就完了，面板里看不见）。分组上线后
    请改用 :meth:`EmoticonStore.add_faces` —— 它会把路径记进组里，
    表情才真的"进得了表情库"。
    """
    import shutil

    folder = custom_face_dir(data_root)
    added = 0
    for src in paths:
        if not os.path.isfile(src):
            continue
        stem, ext = os.path.splitext(os.path.basename(src))
        if ext.lower() not in FACE_EXTENSIONS:
            continue
        target = os.path.join(folder, stem + ext)
        i = 1
        while os.path.exists(target):
            target = os.path.join(folder, f"{stem}_{i}{ext}")
            i += 1
        try:
            shutil.copy2(src, target)
            added += 1
        except OSError:
            continue
    return added


def folder_faces(folder: str) -> list[str]:
    """目录里的表情图片（**不递归**）。对应"导入目录中的表情库"。"""
    if not folder or not os.path.isdir(folder):
        return []
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    out: list[str] = []
    for name in names:
        path = os.path.join(folder, name)
        if os.path.splitext(name)[1].lower() in FACE_EXTENSIONS and os.path.isfile(path):
            out.append(path)
    return out


def _copy_out(paths: Sequence[str], folder: str) -> tuple[int, int]:
    """把表情文件复制到目标目录，返回 ``(成功数, 失败数)``。"""
    import shutil

    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        return (0, len(paths))
    ok = fail = 0
    for src in paths:
        try:
            shutil.copy2(src, os.path.join(folder, os.path.basename(src)))
            ok += 1
        except OSError:
            fail += 1
    return (ok, fail)


# --------------------------------------------------------------------------
# 表情分组
# --------------------------------------------------------------------------
# 官网 id7："表情面板中表情管理中新增表情分组功能，方便对表情进行分组管理显示"，
# 教程页 blog_c0bac9630101aozk 补了操作细节：点「新增分组」建组；「表情管理」
# 面板里可以**修改、新增、删除、移动、导出**；「导入目录中的表情库」把某个
# 目录里的所有表情文件加进**当前选中的组**。
#
# 中文串（`feiq_intel/strings_utf16.txt`）里能对上的原话：
#   `默认表情组不能删除!`（60106）、`新增分组`（38350）、`重命名组`（56380）、
#   `表情组选择`（43688）、`导入表情库`/`导出表情库`/`导出所有表情库`、
#   `导入目录中的表情库`、`成功增加了 %d 个表情至表情库. %d 个增加失败!`、
#   `成功导出 %d 个表情!`、`已删除表情!`、`导入失败,末发现表情文件`。

#: 默认表情组 —— 原版里它**不能删除**（也不能改名，否则"默认"就没意义了）。
DEFAULT_GROUP = "默认表情组"

#: 分组信息落盘的文件名，放在数据目录下、与 ``CustomFace`` 并列。
GROUP_FILE = "face_groups.json"


@dataclass
class EmoticonGroup:
    """一个表情组。``builtin`` 的组不能删除、不能改名。"""

    name: str
    faces: list[str] = field(default_factory=list)
    builtin: bool = False

    def to_dict(self) -> dict:
        return {"name": self.name, "faces": list(self.faces)}

    @classmethod
    def from_dict(cls, raw: object) -> "EmoticonGroup":
        """容错解析 —— 配置文件用户能手改，**坏数据不能让程序起不来**。"""
        if isinstance(raw, str):  # 兼容只写了组名的简写
            raw = {"name": raw}
        if not isinstance(raw, dict):
            return cls(name="")
        faces = raw.get("faces")
        return cls(
            name=str(raw.get("name", "")).strip(),
            faces=[str(p) for p in faces if isinstance(p, str)] if isinstance(faces, list) else [],
        )


class EmoticonStore:
    """表情分组的数据源。

    刻意**不依赖 Qt** —— 分组逻辑（新增/改名/删除/移动/导入/导出）全是纯
    Python + 文件操作，这样能直接单测，不用起窗口。

    图片本身仍放在 ``CustomFace`` 目录（与原版一致），组里只记**绝对路径**。
    路径失效（用户手工删了文件）的项在**读取时跳过**，但不从配置里剔除：
    换台机器挂回移动硬盘时路径还会回来，悄悄删掉用户的分组数据比留一条
    空记录更糟。
    """

    def __init__(self, data_root: Optional[str] = None) -> None:
        self.data_root = data_root
        self._groups: list[EmoticonGroup] = []
        self.load()

    # -- 落盘 -----------------------------------------------------------

    @property
    def path(self) -> str:
        from ..store.config import data_dir

        return os.path.join(self.data_root or data_dir(), GROUP_FILE)

    def load(self) -> None:
        raw: object = None
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError):
            raw = None

        groups: list[EmoticonGroup] = []
        if isinstance(raw, dict) and isinstance(raw.get("groups"), list):
            for item in raw["groups"]:  # type: ignore[union-attr]
                group = EmoticonGroup.from_dict(item)
                if group.name and group.name not in {g.name for g in groups}:
                    groups.append(group)

        if not any(g.name == DEFAULT_GROUP for g in groups):
            groups.insert(0, EmoticonGroup(name=DEFAULT_GROUP))
        for group in groups:
            group.builtin = group.name == DEFAULT_GROUP
        # 默认组永远排第一（原版也是），其余保持原有相对顺序
        groups.sort(key=lambda g: 0 if g.builtin else 1)
        self._groups = groups

    def save(self) -> bool:
        """原子写（先写 ``.tmp`` 再 ``os.replace``）—— 写坏一次就丢整份分组配置。"""
        payload = {"version": 1, "groups": [g.to_dict() for g in self._groups]}
        try:
            folder = os.path.dirname(self.path)
            if folder:
                os.makedirs(folder, exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
            return True
        except OSError:
            return False

    # -- 读 -------------------------------------------------------------

    @property
    def groups(self) -> list[EmoticonGroup]:
        return list(self._groups)

    def group_names(self) -> list[str]:
        return [g.name for g in self._groups]

    def index_of(self, name: str) -> int:
        for index, group in enumerate(self._groups):
            if group.name == name:
                return index
        return -1

    def _group_at(self, index: int) -> Optional[EmoticonGroup]:
        try:
            return self._groups[int(index)]
        except (IndexError, TypeError, ValueError):
            return None

    def faces(self, group_index: int = 0) -> list[str]:
        """组内**确实存在**的表情图片（按文件名排序，显示顺序稳定）。"""
        group = self._group_at(group_index)
        if group is None:
            return []
        alive = [p for p in group.faces if p and os.path.isfile(p)]
        return sorted(alive, key=lambda p: os.path.basename(p).lower())

    def count(self, group_index: int = 0) -> int:
        return len(self.faces(group_index))

    # -- 组管理 ---------------------------------------------------------

    def add_group(self, name: str) -> str:
        """新增分组。返回**空串**表示成功，否则是给用户看的错误原因。"""
        name = (name or "").strip()
        if not name:
            return "分组名称不能为空!"
        if self.index_of(name) >= 0:
            return "分组名称已存在!"
        self._groups.append(EmoticonGroup(name=name))
        self.save()
        return ""

    def rename_group(self, index: int, name: str) -> str:
        group = self._group_at(index)
        if group is None:
            return "您还没有选择要修改的组名称。"
        if group.builtin:
            return "默认表情组不能改名!"
        name = (name or "").strip()
        if not name:
            return "分组名称不能为空!"
        other = self.index_of(name)
        if other >= 0 and other != int(index):
            return "分组名称已存在!"
        group.name = name
        self.save()
        return ""

    def remove_group(self, index: int) -> str:
        group = self._group_at(index)
        if group is None:
            return "您还没有选择要删除的分组!"
        if group.builtin:
            return "默认表情组不能删除!"
        self._groups.pop(int(index))
        self.save()
        return ""

    def move_group(self, index: int, delta: int) -> bool:
        """把组往上/往下挪一格。默认组钉在第一位，动不了。"""
        try:
            index = int(index)
            delta = int(delta)
        except (TypeError, ValueError):
            return False
        group = self._group_at(index)
        if group is None or group.builtin or delta == 0:
            return False
        floor = 1 if self._groups and self._groups[0].builtin else 0
        target = index + delta
        if target < floor or target >= len(self._groups):
            return False
        self._groups.insert(target, self._groups.pop(index))
        self.save()
        return True

    # -- 表情增删 / 导入导出 ---------------------------------------------

    def add_faces(self, paths: Iterable[str], group_index: int = 0) -> tuple[int, int]:
        """把图片加进某个组（同时复制进 ``CustomFace``，与原版落盘位置一致）。

        返回 ``(成功数, 失败数)``。**已经在表情目录里的文件不重复复制**，
        只登记路径 —— 用户从 ``CustomFace`` 里挑图片时不该多出一堆副本。
        """
        group = self._group_at(group_index)
        if group is None:
            return (0, 0)
        ok = fail = 0
        for src in paths:
            if not isinstance(src, str) or not os.path.isfile(src):
                fail += 1
                continue
            if os.path.splitext(src)[1].lower() not in FACE_EXTENSIONS:
                fail += 1
                continue
            target = self._copy_in(src)
            if target is None:
                fail += 1
                continue
            if target not in group.faces:
                group.faces.append(target)
            ok += 1
        if ok:
            self.save()
        return (ok, fail)

    def _copy_in(self, src: str) -> Optional[str]:
        """复制进表情目录；重名自动改名（原版"自动重命名文件（夹），否则会覆盖"）。"""
        import shutil

        folder = custom_face_dir(self.data_root)
        stem, ext = os.path.splitext(os.path.basename(src))
        src_key = os.path.normcase(os.path.abspath(src))
        target = os.path.join(folder, stem + ext)
        index = 1
        while os.path.exists(target) and os.path.normcase(os.path.abspath(target)) != src_key:
            target = os.path.join(folder, f"{stem}_{index}{ext}")
            index += 1
        if os.path.normcase(os.path.abspath(target)) == src_key:
            return target  # 本来就在表情目录里
        try:
            shutil.copy2(src, target)
        except OSError:
            return None
        return target

    def remove_face(self, group_index: int, path: str) -> bool:
        """把某个表情移出组。**只解除登记，不删磁盘文件** —— 它同时可能挂在别的组里。"""
        group = self._group_at(group_index)
        if group is None or path not in group.faces:
            return False
        group.faces.remove(path)
        self.save()
        return True

    def import_folder(self, folder: str, group_index: int = 0) -> tuple[int, int]:
        """``导入目录中的表情库`` —— 目录里的所有表情加进指定组。"""
        return self.add_faces(folder_faces(folder), group_index)

    def export_group(self, group_index: int, folder: str) -> tuple[int, int]:
        """``导出表情库`` —— 把组里的表情复制到目标目录。"""
        if self._group_at(group_index) is None or not folder:
            return (0, 0)
        return _copy_out(self.faces(group_index), folder)

    def export_all(self, folder: str) -> tuple[int, int]:
        """``导出所有表情库``。同一张图挂在多个组里时只导出一次。"""
        if not folder:
            return (0, 0)
        unique: list[str] = []
        for index in range(len(self._groups)):
            for path in self.faces(index):
                if path not in unique:
                    unique.append(path)
        return _copy_out(unique, folder)

    # -- 展示 -----------------------------------------------------------

    def menu(self, group_index: int = 0, limit: Optional[int] = None) -> list[Emoticon]:
        """某个组要显示的表情项。

        默认组里既有内置码表情、也有用户加进来的图片表情 —— 原版的
        "默认表情组"就是内建那套，用户往里加图不会另开一组。
        """
        group = self._group_at(group_index)
        if group is None:
            return []
        items: list[Emoticon] = []
        if group.builtin:
            items.extend(builtin_emoticons())
        for path in self.faces(group_index):
            items.append(
                Emoticon(token=path, emoji="", label=os.path.basename(path), face=path)
            )
        return items[:limit] if limit else items


#: 进程内共用的 store（UI 反复建面板，不必反复读盘）
_STORE: Optional[EmoticonStore] = None


def store(data_root: Optional[str] = None) -> EmoticonStore:
    """取共享的 :class:`EmoticonStore`；传 ``data_root`` 则强制重建。"""
    global _STORE
    if _STORE is None or data_root is not None:
        _STORE = EmoticonStore(data_root)
    return _STORE


def reset_store() -> None:
    """丢弃缓存（测试用；改了 ``data_dir`` 之后也要调一次）。"""
    global _STORE
    _STORE = None
