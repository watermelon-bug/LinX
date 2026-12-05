"""把带 ``{/font;...;}`` 标记的正文渲染成 Qt 富文本 HTML。

解析在 :mod:`linx.protocol.richtext`（纯协议层，不依赖 Qt），
这里只负责"把 :class:`~linx.protocol.richtext.Run` 变成 HTML 片段"。

为什么要单独一层：聊天气泡（``QTextBrowser`` / ``QLabel``）和聊天记录
查看器（``QTextBrowser``）都要渲染同一条消息，渲染规则只该有一份。

**安全**：正文一律先过 :func:`linx.ui.emoticons.render`，它会做 HTML 转义，
所以用户发 ``<img src=...>`` 不会被当标签解析；字体名里可能带引号，
在 :func:`spec_css` 里也做了剔除。
"""

from __future__ import annotations

import re
from typing import Optional

from ..model.message import Message
from ..protocol.richtext import FontSpec, Run, split_runs
from . import emoticons as emo

#: 字体名白名单：中英文、数字、空格、连字符、下划线。
#:
#: 用白名单而不是"删掉引号"，是因为字体名来自**对端报文**，而它会被原样
#: 拼进 CSS 声明串。黑名单总有漏的（``;`` ``:`` ``}`` ``/*`` …），
#: 一旦漏进 CSS 就能改写后面的声明。
_SAFE_FAMILY_RE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff \-_]")


def _clean_family(family: str) -> str:
    """字体名要放进 ``font-family:...``，只保留白名单字符。"""
    return _SAFE_FAMILY_RE.sub("", family).strip()


def spec_css(spec: FontSpec, *, base_color: str) -> str:
    """把一个 :class:`FontSpec` 变成 CSS 声明串。

    颜色上有个取舍：飞秋的颜色字段**恒有值**（黑色就是 ``0``），
    所以不能"有值就用" —— 否则对方用默认黑字发消息，我们这边在深色
    主题下会渲染成一团看不见的黑。因此把 ``0`` 视为"没设置"，
    一律用气泡自己的正文色 :obj:`base_color`。

    字号用磅值：``-16`` 逻辑单位按 96 DPI 换算即 12pt，是中文 IM 的常见
    默认值，缩放任其跟随系统，不再另做 DPI 猜测。
    """
    declarations = [
        "color:" + (spec.qss_color if spec.has_color() else base_color)
    ]

    point_size = spec.point_size
    if point_size > 0:
        declarations.append(f"font-size:{point_size:g}pt")

    family = _clean_family(spec.family)
    if family:
        declarations.append(f"font-family:'{family}'")

    if spec.bold:
        declarations.append("font-weight:bold")
    if spec.italic:
        declarations.append("font-style:italic")

    return ";".join(declarations)


def render_run(run: Run, *, base_color: str) -> str:
    """渲染单个分段。

    没有字体规格的分段也照样套一个颜色 span：这样 :func:`render_runs`
    的输出始终自带正文色，调用方把它塞进任何容器都不会"漏色"。
    """
    body = emo.render(run.text)
    if run.spec is None:
        return f'<span style="color:{base_color}">{body}</span>'
    # 下划线 / 删除线用标签而不是 CSS：Qt 的富文本引擎对这两个标签的
    # 支持是确定的，对 text-decoration 的支持则随版本而有差异。
    if run.spec.strikeout:
        body = f"<s>{body}</s>"
    if run.spec.underline:
        body = f"<u>{body}</u>"
    return f'<span style="{spec_css(run.spec, base_color=base_color)}">{body}</span>'


def render_runs(runs: list[Run], *, base_color: str) -> str:
    return "".join(render_run(run, base_color=base_color) for run in runs)


def render_text(text: str, *, base_color: str) -> str:
    """渲染一段可能带标记的正文（不要求先构造 :class:`Message`）。"""
    return render_runs(split_runs(text), base_color=base_color)


def render_message(
    message: Message, *, base_color: str, plain_text: Optional[str] = None
) -> str:
    """渲染一条消息的正文，返回可直接喂给富文本控件的 HTML 片段。

    :param plain_text: 覆盖 :attr:`Message.text`，用于消息还在增量拼装、
                       ``rich_source`` 尚未生成的场景。此时按纯文本渲染。
    """
    if plain_text is not None:
        return f'<span style="color:{base_color}">{emo.render(plain_text)}</span>'

    runs = message.rich_runs
    if not runs:
        # 没有富文本：保持和改造前一模一样的纯文本路径
        return f'<span style="color:{base_color}">{emo.render(message.text)}</span>'

    return render_runs(runs, base_color=base_color)
