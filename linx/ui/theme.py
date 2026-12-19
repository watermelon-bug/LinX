"""皮肤与主题。

飞秋原版内置 8 套皮肤（[RE] 来自字符串资源）：贵族紫 / 水晶蓝 / 天际蓝 /
苹果绿 / 沙漠黄 / 玫瑰红 / Windows 经典 / 自定义。原版是位图皮肤
（``skin\\skin%08x.bmp``），一套就要上百 KB；跨平台复写改用**配色方案 + QSS**
动态生成，体积几乎为零，还能自动适配高 DPI 与深浅色。

两处产品决策：

1. **不照抄原版的配色**（版权，§2.34）。薄荷绿那套逐像素采样值连同原版位图
   一起移除。
2. **但要照抄原版的"格局"**（§2.111）。2026-11 用户的要求原话是"对齐下原版
   界面风格，但不要照抄配色"——所以在 :class:`Palette` 上加了一个 ``chrome``
   维度：``modern`` 是圆角 + 中性分隔线 + 浅色选中底；``classic`` 是**原版那种
   直角 + 主色系刻痕 + 纯白选中格 + 顶部一整块连续渐变**。配色仍然是我们自己
   的（钢蓝 / 陶土），只有"带的层次与色阶走势"跟原版走。

原版那套格局是逐像素量出来的（``shots/_orig_now.bmp``，203×601 主窗实拍）::

    y   0..  99  标题栏 + 资料区   **一整块连续渐变**，无断点
                 实测 (104,226,185) → (179,235,222)：亮度几乎不变，
                 **只有饱和度从 54% 降到 24%**（这就是"上面实、下面虚"的来源）
    y 100.. 100  1px 主色系分隔线（比两侧深约 40 档，是"刻痕"不是高光）
    y 101.. 122  搜索框（白底 + 1px 边）
    y 123.. 123  1px 分隔线
    y 124.. 155  图标行   (211,244,235) → (187,237,221)  竖向渐变
    y 156.. 157  2px 分隔线
    y 158.. 530  列表区（纯白，行高 **32px**）
    y 531.. 531  1px 分隔线
    y 532.. 600  底排     (255,254,254) → (199,238,232)  白→色，竖向渐变

即：**每一条横带都是一个竖向渐变，带与带之间是一条比两侧深的主色系 1px
刻痕**。现代那套（``modern``）把渐变压平成了近似纯色，切肤时"只有主色在
变"——这正是用户说"换肤感觉弱"的原因。
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from string import Template
from typing import Optional

from PySide6.QtGui import QColor, QFont
from ..i18n import tr


#: 界面基准字号（pt），**按平台分档**（§2.61）：
#:
#: * Windows = **9pt**。逐像素定案：原版主窗好友树/搜索框就是宋体 9pt
#:   （12px **点阵**，字形锐利）。提到 10pt 反而比原版大一号 —— 分组标题
#:   「我的好友 (0)」墨迹宽度：原版 71px / 9pt 73px / 10pt 84px。
#: * 其他平台 = **10pt**。Linux 没有宋体点阵，9pt 走的是矢量轮廓（12px 抗锯齿），
#:   又小又虚；而 GNOME/KDE 的默认界面字号本来就是 10~11pt，9pt 会显得比系统
#:   其他窗口都小一圈（用户对 1.4.9 Linux 版的反馈原话是"字体又小又丑"）。
#:
#: 注意这里**只影响普通控件**（列表、搜索框、按钮、菜单…）。聊天区的正文/输入框
#: 走下面独立的 MESSAGE_FONT_PT，两边不要混。
BASE_FONT_PT = 9 if sys.platform == "win32" else 10

#: 聊天**消息区**字号（pt）。§2.61 逐像素量原版：消息头 "haha 13:47:38" 墨迹
#: 12px、正文 "中华人民共和国" 墨迹 15px —— 两者都是 **12pt(16px) 宋体**，
#: 只是汉字字身比小写字母高。我们以前跟着全局 9pt，正文小了一整圈（12px vs 16px）。
MESSAGE_FONT_PT = 12

#: 聊天**输入框**字号（pt）。原版输入区与消息正文同号，略降一点给 4 行留余量。
INPUT_FONT_PT = 12




@dataclass(frozen=True)
class Palette:
    """一套皮肤的配色。"""

    key: str
    label: str
    primary: str
    """主色：标题栏、选中项、发送气泡"""

    primary_dark: str
    primary_light: str
    accent: str
    """强调色：未读角标、链接"""

    window_bg: str
    panel_bg: str
    list_bg: str
    """聊天区背景"""

    border: str
    text: str
    text_muted: str
    bubble_in: str
    """对方气泡（浅色）"""

    bubble_out_text: str = "#ffffff"
    """自己气泡上的文字颜色"""

    on_primary: str = ""
    """主色填充上的文字/图标色。空 = 按主色亮度自动取黑/白（见 on_primary_c）；
    Apple 深色皮肤的主色是浅蓝，白字不达标，所以这里显式给深色。"""

    dark: bool = False

    # ---- 原版位图皮肤的分区色（§2.15 从虚机里的原版逐像素采样）----
    # 留空表示"这套皮肤用现代配色"，QSS 会回退到 primary 系；只有 linx 皮肤填满。
    title_from: str = ""
    """标题栏渐变起始色（上）"""

    title_to: str = ""
    """标题栏渐变结束色（下）"""

    profile_from: str = ""
    """顶部个人资料区渐变起始色"""

    profile_to: str = ""
    """顶部个人资料区渐变结束色"""

    notice_bg: str = ""
    """提示条底色（原版是淡黄）"""

    notice_fg: str = ""
    """提示条正文色"""

    notice_link: str = ""
    """提示条链接色（原版纯红下划线）"""

    icon_bar_bg: str = ""
    """图标行底色"""

    bottom_bar_bg: str = ""
    """底部工具排底色"""

    group_fg: str = ""
    """好友树分组标题文字色（原版纯蓝粗体）"""

    peer_fg: str = ""
    """好友树联系人名字色（原版深蓝粗体）"""

    peer_sub_fg: str = ""
    """好友树联系人第二行（IP）文字色"""

    # ---- 聊天窗的分区色（§2.16 从虚机里原版 1 对 1 聊天窗采样）----
    # 原版聊天窗整套外壳也是薄荷绿的：标题栏 #6be3b9→#71e2bc、快捷工具条
    # #8ce6ca、输入区 #e8f5f1、底部按钮条 #78e4c6；右栏是极浅的绿白 #f1f9f1，
    # 而**消息区和输入框都是纯白**。
    chat_tool_bg: str = ""
    """聊天窗快捷工具条底色"""

    chat_edit_bg: str = ""
    """聊天窗输入区（含编辑工具栏）底色"""

    chat_foot_bg: str = ""
    """聊天窗底部按钮条底色"""

    chat_side_bg: str = ""
    """聊天窗右侧栏底色"""

    chat_view_bg: str = ""
    """聊天窗消息区底色（§2.26 采样：原版是**纯白**，不是淡绿）"""

    # ---- 格局维度（§2.111）----
    chrome: str = "modern"
    """界面格局。合法值三个（其它值一律按 ``modern`` 处理）：

    * ``"modern"``  —— 圆角控件 + 中性灰分隔线 + 主色浅底选中格（2026-10 起
      的默认观感）。
    * ``"classic"`` —— **原版飞秋那套格局**：直角（radius=0）、带间用主色系
      刻痕 1px、图标行选中格是**纯白**、顶部标题栏与资料区共用**一条连续
      渐变**（不出现"标题栏比资料区暗"的断口）。
    * ``"apple"``   —— **Apple（macOS/iOS）设计语言**（1.10.18 起默认）：
      平色表面 + 发丝分隔线 + 圆角控件 + 单色强调蓝；字体改用系统 UI 字体
      （关掉宋体点阵），图标行是"浅色胶囊选中"，头像改成圆形首字母。
      样式表整份由 :func:`_build_apple_qss` 生成，不复用 classic/modern 模板。

    配色不跟着这个字段走 —— ``classic`` 只是把形状与色阶走势对齐原版。
    """

    radius: int = 6
    """控件圆角（px）。``0`` = 直角（原版）；``chrome="classic"`` 的皮肤
    一律填 0，``modern`` 用 6。各处的派生值见 :func:`build_qss` 开头。"""

    def qcolor(self, name: str) -> QColor:
        return QColor(getattr(self, name))

    # 回退属性：非 linx 皮肤没填这些字段时用 primary 系顶上，保证 QSS 永远不会
    # 出现空色值（空字符串会整条样式失效）。
    @property
    def chat_view_c(self) -> str:
        # 原版消息区是纯白；暗色皮肤不跟着白（会晃眼），回退面板色
        return self.chat_view_bg or (self.panel_bg if self.dark else "#ffffff")
    @property
    def title_a(self) -> str:
        return self.title_from or self.primary

    @property
    def title_b(self) -> str:
        return self.title_to or self.primary_dark

    @property
    def profile_a(self) -> str:
        return self.profile_from or self.panel_bg

    @property
    def profile_b(self) -> str:
        return self.profile_to or self.panel_bg

    # ---- 格局派生（§2.111）----
    @property
    def is_classic(self) -> bool:
        """是否走"原版格局"（直角 + 主色系刻痕 + 纯白选中格）。"""
        return self.chrome == "classic"

    @property
    def is_apple(self) -> bool:
        """是否走 Apple 设计语言（平色表面 + 圆角 + 系统 UI 字体）。"""
        return self.chrome == "apple"

    @property
    def sep_c(self) -> str:
        """横带之间那条 1px 线的颜色。

        原版是**主色系中间调**（实测 ``#69cdaf``，比两侧的 ``#b9eede`` 深约
        45%，但绝不是深色硬线）。所以这里把 primary **提亮 34%** 再当刻痕用：
        提亮不足会变成一条黑边（实测太硬），提亮过头线就消失了。
        ``modern`` 沿用中性 ``border``，免得把"白底细线"的现有观感改掉。
        """
        return _shade(self.primary, 0.34) if self.is_classic else self.border

    @property
    def frame_dark_c(self) -> str:
        """窗口最外圈那条边线的**深色一半**（原版 ``#4b927a``，比刻痕深得多）。"""
        return _shade(self.primary, -0.06) if self.is_classic else self.border

    @property
    def sep_hi_c(self) -> str:
        """窗口最上/最下那条边线的**浅色一半**（原版 ``#9decd1``）。"""
        return _shade(self.primary, 0.20) if self.is_classic else self.border

    @property
    def tab_active_c(self) -> str:
        """图标行"当前这一格"的底色。

        原版是**纯白铺满整块 32px**（§2.19 逐像素：激活格 y126..157 全白），
        不是渐变、也不是半透明 —— ``modern`` 保持原来的浅渐变。
        """
        return self.panel_bg if self.is_classic else ""

    @property
    def notice_bg_c(self) -> str:
        return self.notice_bg or self.primary_light

    @property
    def notice_fg_c(self) -> str:
        return self.notice_fg or self.text

    @property
    def notice_link_c(self) -> str:
        return self.notice_link or self.accent

    @property
    def icon_bar_c(self) -> str:
        return self.icon_bar_bg or self.window_bg

    @property
    def bottom_bar_c(self) -> str:
        return self.bottom_bar_bg or self.window_bg

    @property
    def chat_tool_c(self) -> str:
        return self.chat_tool_bg or self.panel_bg

    @property
    def chat_tool_c2(self) -> str:
        """聊天窗快捷工具条渐变的**下端**色。

        原版聊天窗的标题栏 + 工具条是**一整块连续竖向渐变**（§2.19 ⑦ 逐像素
        实测：y2..y82 之间没有任何色阶跳变，颜色从 (97,226,182) 一路走到
        (197,237,231)）。所以工具条不能刷纯色 —— 纯色会让顶带下半截比原版
        暗约 50 档，肉眼能看出"上下两块"。

        下端色按实测那段的斜率（+48R / +6G / +23B）从 ``chat_tool_c`` 推出来，
        换肤时跟着走。
        """
        c = QColor(self.chat_tool_c)
        return QColor(
            min(255, c.red() + 48),
            min(255, c.green() + 6),
            min(255, c.blue() + 23),
        ).name()

    @property
    def chat_edit_c(self) -> str:
        return self.chat_edit_bg or self.panel_bg

    @property
    def chat_foot_c(self) -> str:
        return self.chat_foot_bg or self.panel_bg

    @property
    def chat_side_c(self) -> str:
        return self.chat_side_bg or self.window_bg

    @property
    def group_fg_c(self) -> str:
        return self.group_fg or self.text

    @property
    def peer_fg_c(self) -> str:
        return self.peer_fg or self.text

    @property
    def peer_sub_fg_c(self) -> str:
        return self.peer_sub_fg or self.text_muted

    @property
    def on_title_c(self) -> str:
        """标题栏上的文字/图标色：按标题渐变起始色自动取黑或白。"""
        # Apple 格局的标题栏是浅色平底，图标直接用文字色（按主色算会取成白，
        # 白底白图标 = 聊天窗那几颗窗口按钮整个消失）。
        if self.is_apple:
            return self.text
        return _contrast(self.title_a)

    @property
    def on_primary_c(self) -> str:
        """主色（按钮底/选中底）上的文字色：按主色亮度自动取黑或白。

        ``on_primary`` 显式给了就用它 —— Apple 深色那套的主色是浅蓝
        ``#409CFF``，白字对比度只有 2.8，必须配深色字（6.7:1）。
        """
        return self.on_primary or _contrast(self.primary)

    @property
    def on_chat_tool_c(self) -> str:
        """聊天窗快捷工具条上的图标色：按工具条底色亮度自动取黑或白。"""
        return _contrast(self.chat_tool_c)


# --------------------------------------------------------------------------
# 内置皮肤
# --------------------------------------------------------------------------

SKINS: dict[str, Palette] = {
    # ---- 1.10.18：Apple 设计语言（默认）。见 docs/APPLE_UI_REDESIGN.md ----
    # 颜色令牌直接取自 Apple 系统色并做了可读性校准（数字都是 WCAG 对比度，
    # 在 docs/APPLE_UI_REDESIGN.md 里有完整表）：
    #   label #1D1D1F on white 16.8:1；secondary #636366 6.0:1；
    #   主色 #0071E3 白字 4.70:1、自身在白底 4.70:1；
    #   徽标红 #D70015 白字 5.38:1。深色：主色 #409CFF 配深色字 #0B1220 6.7:1。
    "apple_light": Palette(
        key="apple_light",
        label="Apple 浅色",
        primary="#0071E3",
        primary_dark="#005BB5",
        primary_light="#E8F1FC",
        accent="#D70015",
        window_bg="#F5F5F7",
        panel_bg="#FFFFFF",
        list_bg="#FFFFFF",
        border="#D8D8DC",
        text="#1D1D1F",
        text_muted="#636366",
        bubble_in="#FFFFFF",
        on_primary="#FFFFFF",
        chrome="apple",
        radius=10,
    ),
    "apple_dark": Palette(
        key="apple_dark",
        label="Apple 深色",
        primary="#409CFF",
        primary_dark="#66B2FF",
        primary_light="#14385A",
        accent="#CC2E24",
        window_bg="#1C1C1E",
        panel_bg="#2C2C2E",
        list_bg="#1C1C1E",
        border="#48484A",
        text="#F5F5F7",
        text_muted="#AEAEB2",
        bubble_in="#2C2C2E",
        on_primary="#0B1220",
        dark=True,
        chrome="apple",
        radius=10,
    ),
    # ---- §2.111 原版**格局** + 自有配色（用户 2026-11：对齐风格但不照抄配色）----    # 形状从原版逐像素量出来：直角、行高 32、带间 1px 主色系刻痕、图标行选中
    # 格纯白、标题栏与资料区**一条连续渐变**。颜色是我们自己的两套：
    #   钢蓝（冷、适合办公）/ 陶土（暖、辨识度高）。
    # ⚠️ 渐变必须"上实下虚"（饱和度降、亮度基本不变）—— 这是原版那条
    #   (104,226,185)→(179,235,222) 的走势。写成"上浅下深"会立刻不像。
    "steel": Palette(
        key="steel",
        label="钢蓝",
        primary="#2D5B8E",
        primary_dark="#1E4166",
        primary_light="#E7EEF6",
        accent="#C2622B",
        window_bg="#EEF2F6",
        panel_bg="#FFFFFF",
        list_bg="#FFFFFF",
        border="#C2D1DF",
        text="#1B2836",
        text_muted="#6B7C8D",
        bubble_in="#FFFFFF",
        # 标题栏 20px：7E9CBC → 9DB5CE；资料区 77px 从同一个 9DB5CE 一路
        # 淡到 DCE6F0 —— 两段端点相接，肉眼是一整块渐变（原版就是这样）。
        title_from="#7E9CBC",
        title_to="#9DB5CE",
        profile_from="#9DB5CE",
        profile_to="#DCE6F0",
        icon_bar_bg="#C9D8E7",
        bottom_bar_bg="#D7E3EE",
        group_fg="#1E4166",
        peer_fg="#1B2836",
        peer_sub_fg="#6B7C8D",
        chat_view_bg="#FFFFFF",
        chat_side_bg="#F5F8FB",
        chat_edit_bg="#EDF2F7",
        chat_foot_bg="#D7E3EE",
        chrome="classic",
        radius=0,
    ),
    "clay": Palette(
        key="clay",
        label="陶土",
        primary="#A85A3C",
        primary_dark="#7E3D26",
        primary_light="#F7EAE4",
        accent="#2F6E8F",
        window_bg="#F8F2EE",
        panel_bg="#FFFFFF",
        list_bg="#FFFFFF",
        border="#DCC8BE",
        text="#2E211B",
        text_muted="#8A7568",
        bubble_in="#FFFFFF",
        title_from="#C98872",
        title_to="#DAAB9A",
        profile_from="#DAAB9A",
        profile_to="#F5E7E1",
        icon_bar_bg="#E8CFC4",
        bottom_bar_bg="#EFDCD3",
        group_fg="#7E3D26",
        peer_fg="#2E211B",
        peer_sub_fg="#8A7568",
        chat_view_bg="#FFFFFF",
        chat_side_bg="#FBF7F4",
        chat_edit_bg="#F7EFEA",
        chat_foot_bg="#EFDCD3",
        chrome="classic",
        radius=0,
    ),
    # ---- §2.34 开源 UI 风格四套（用户从 4 张效果图里全选）----
    # ★ 版权决定（用户 2026-10-17 拍板）：不再保留"飞秋青"那套**逐像素采样
    # 原版飞秋**的配色（连同 assets/orig 的原版位图一起移除），当时默认 UI
    # 改为 Fluent（**1.8.23 起默认改为 steel「原版格局」，见 §2.111**）；
    # 旧配置里的 skin="linx" 由 get_palette 回退到 DEFAULT_SKIN。
    # 配色表取自各开源主题官方值；深色两套沿用"只填核心字段、分区色走
    # 回退属性"的做法。
    "purple": Palette(
        key="purple",
        label="贵族紫",
        primary="#7c4dff",
        primary_dark="#5a2fd8",
        primary_light="#efe8ff",
        accent="#ff4081",
        window_bg="#f7f5fb",
        panel_bg="#ffffff",
        list_bg="#fbfaff",
        border="#e2ddf0",
        text="#2b2440",
        text_muted="#8a83a3",
        bubble_in="#ffffff",
    ),
    "crystal": Palette(
        key="crystal",
        label="水晶蓝",
        primary="#1e88e5",
        primary_dark="#1565c0",
        primary_light="#e3f2fd",
        accent="#00bcd4",
        window_bg="#f4f8fc",
        panel_bg="#ffffff",
        list_bg="#fafcff",
        border="#d6e4f0",
        text="#1c2b3a",
        text_muted="#7c8fa3",
        bubble_in="#ffffff",
    ),
    "sky": Palette(
        key="sky",
        label="天际蓝",
        primary="#0288d1",
        primary_dark="#01579b",
        primary_light="#e1f5fe",
        accent="#26c6da",
        window_bg="#f5fafd",
        panel_bg="#ffffff",
        list_bg="#fafdff",
        border="#d4e7f2",
        text="#16303f",
        text_muted="#7996a6",
        bubble_in="#ffffff",
    ),
    "apple": Palette(
        key="apple",
        label="苹果绿",
        primary="#43a047",
        primary_dark="#2e7d32",
        primary_light="#e8f5e9",
        accent="#8bc34a",
        window_bg="#f5faf5",
        panel_bg="#ffffff",
        list_bg="#fafdFA",
        border="#d8ead9",
        text="#1e3320",
        text_muted="#7b977d",
        bubble_in="#ffffff",
    ),
    "desert": Palette(
        key="desert",
        label="沙漠黄",
        primary="#f9a825",
        primary_dark="#f57f17",
        primary_light="#fff8e1",
        accent="#ff7043",
        window_bg="#fdfaf3",
        panel_bg="#ffffff",
        list_bg="#fffdf7",
        border="#efe3c8",
        text="#3a2f16",
        text_muted="#9d8f6a",
        bubble_in="#ffffff",
    ),
    "rose": Palette(
        key="rose",
        label="玫瑰红",
        primary="#e91e63",
        primary_dark="#c2185b",
        primary_light="#fce4ec",
        accent="#ff8a65",
        window_bg="#fdf5f7",
        panel_bg="#ffffff",
        list_bg="#fffafc",
        border="#f2d7df",
        text="#3d1f28",
        text_muted="#a5808c",
        bubble_in="#ffffff",
    ),
    "classic": Palette(
        key="classic",
        label="Windows 经典",
        primary="#0a5cd6",
        primary_dark="#08429b",
        primary_light="#dce8fa",
        accent="#c42b1c",
        window_bg="#f0f0f0",
        panel_bg="#ffffff",
        list_bg="#ffffff",
        border="#c8c8c8",
        text="#1a1a1a",
        text_muted="#767676",
        bubble_in="#f2f2f2",
    ),
    "graphite": Palette(
        key="graphite",
        label="石墨深色",
        primary="#4f8cf7",
        primary_dark="#2f6bd8",
        primary_light="#1e2733",
        accent="#ff8a65",
        window_bg="#14181f",
        panel_bg="#1b2029",
        list_bg="#171c24",
        border="#2a3240",
        text="#e6eaf2",
        text_muted="#8b96a8",
        bubble_in="#232a35",
        dark=True,
    ),
    # ---- §2.34 开源 UI 风格四套（用户从 4 张效果图里全选）----
    # 配色表均取自各开源主题的官方值；深色两套沿用石墨深色的"只填核心
    # 字段、分区色走回退属性"的做法，避免每套手填 20 个分区。
    "fluent": Palette(
        key="fluent",
        label="Fluent 浅色",
        primary="#0067C0",
        primary_dark="#005BA1",
        primary_light="#EFF6FC",
        accent="#C42B1C",
        window_bg="#F3F3F3",
        panel_bg="#FFFFFF",
        list_bg="#FFFFFF",
        border="#E0E0E0",
        text="#1B1B1B",
        text_muted="#616161",
        bubble_in="#FFFFFF",
        title_from="#F3F3F3",
        title_to="#EDEDED",
        profile_from="#F3F3F3",
        profile_to="#FFFFFF",
        icon_bar_bg="#F3F3F3",
        bottom_bar_bg="#F3F3F3",
        group_fg="#005BA1",
        peer_fg="#1B1B1B",
        peer_sub_fg="#616161",
        chat_view_bg="#FFFFFF",
        chat_side_bg="#FAFAFA",
        chat_edit_bg="#FFFFFF",
        chat_foot_bg="#F3F3F3",
    ),
    "material3": Palette(
        key="material3",
        label="Material 3 浅紫",
        primary="#6750A0",
        primary_dark="#4F3D8F",
        primary_light="#E8DEF8",
        accent="#7D5260",
        window_bg="#F3EDF7",
        panel_bg="#ECE6F0",
        list_bg="#F7F2FA",
        border="#D9CFE4",
        text="#1D1B20",
        text_muted="#79747E",
        bubble_in="#FFFFFF",
        title_from="#6750A0",
        title_to="#7C63B0",
        profile_from="#7C63B0",
        profile_to="#EADDFF",
        icon_bar_bg="#ECE6F0",
        bottom_bar_bg="#ECE6F0",
        group_fg="#4F3D8F",
        peer_fg="#1D1B20",
        peer_sub_fg="#79747E",
        chat_view_bg="#FDF9FF",
        chat_side_bg="#F3EDF7",
        chat_edit_bg="#ECE6F0",
        chat_foot_bg="#EADDFF",
    ),
    "catppuccin": Palette(
        key="catppuccin",
        label="Catppuccin 深夜紫",
        primary="#CBA6F7",
        primary_dark="#9D74D6",
        primary_light="#313244",
        accent="#F38BA8",
        window_bg="#181825",
        panel_bg="#1E1E2E",
        list_bg="#181825",
        border="#313244",
        text="#CDD6F4",
        text_muted="#A6ADC8",
        bubble_in="#313244",
        dark=True,
    ),
    "nord": Palette(
        key="nord",
        label="Nord 冷蓝",
        primary="#88C0D0",
        primary_dark="#81A1C1",
        primary_light="#3B4252",
        accent="#BF616A",
        window_bg="#2E3440",
        panel_bg="#3B4252",
        list_bg="#2E3440",
        border="#4C566A",
        text="#ECEFF4",
        text_muted="#D8DEE9",
        bubble_in="#434C5E",
        dark=True,
    ),
}

#: 默认皮肤：1.10.18 起是 Apple 浅色（重新设计 UI）；钢蓝（原版格局）仍在菜单里。
DEFAULT_SKIN = "apple_light"


def get_palette(key: Optional[str]) -> Palette:
    """按 key 取皮肤，未知 key 回退到默认。"""
    if key and key in SKINS:
        return SKINS[key]
    # 允许用中文标签匹配（配置文件里可能存的是 "水晶蓝"）
    if key:
        for p in SKINS.values():
            if p.label == key:
                return p
    return SKINS[DEFAULT_SKIN]


def skin_labels() -> list[tuple[str, str]]:
    """``[(key, label), ...]``，供菜单 / 设置界面下拉框使用。

    标签是数据表的字段，必须在**读取时**翻译；在 `SKINS` 定义处写 `tr()`
    会把语言冻在导入期（§2.238）。
    """
    return [(p.key, tr(p.label)) for p in SKINS.values()]


# --------------------------------------------------------------------------
# 树型控件的度量（皮肤包里的"自定义树型控件"）
# --------------------------------------------------------------------------
# 缺省值是 §2.19 逐像素实测出来的**原版**值（整棵树 18px 网格：分组 1 格、
# 联系人 2 格），皮肤包可以覆盖它们。这里做成"覆盖点"而不是直接把数字写进
# 配置文件，是为了让"没导入皮肤包"和"导入后又删掉包"两种情况**走同一条路径**
# —— 只要没有覆盖值，读出来的就还是原版实测值。

#: 树型控件的默认度量
TREE_DEFAULTS: dict[str, int] = {"group_row": 18, "peer_row": 36, "indent": 0}

_tree_metrics: dict[str, int] = {}


def set_tree_metrics(values: Optional[dict] = None, **kwargs) -> None:
    """覆盖树型控件度量。传 ``None`` / 空字典 = 恢复原版实测值。"""
    _tree_metrics.clear()
    merged = dict(values or {})
    merged.update(kwargs)
    for name, value in merged.items():
        if name not in TREE_DEFAULTS or isinstance(value, bool):
            continue
        if isinstance(value, int):
            _tree_metrics[name] = value


def tree_metric(name: str) -> int:
    """取一项树度量（没被覆盖就是原版实测值）。"""
    return _tree_metrics.get(name, TREE_DEFAULTS.get(name, 0))


# --------------------------------------------------------------------------
# QSS
# --------------------------------------------------------------------------


def _contrast(bg: str) -> str:
    """按背景亮度选深色/白色文字 —— 换肤后文字对比度的最后一道保险（§2.34）。

    亮底（标题栏、主按钮）用近黑字，暗底用白字；阈值取 150（0-255 感知亮度）。
    """
    c = QColor(bg)
    lum = 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue()
    return "#1b1b1b" if lum >= 150 else "#ffffff"


def _shade(color: str, delta: float) -> str:
    """同色系深浅色：按 HSL 亮度偏移（``delta`` ∈ [-1,1]，正 = 提亮）。

    §2.34：可换色分区（标题栏/图标行/底排/好友树渐变…）原先写死的是"飞秋青"
    的逐像素采样值，切皮肤时**只有一部分换了**（用户实测"下面一大半都没换"）。
    改成从调色板字段派生，任何皮肤下深浅关系都成立。
    """
    c = QColor(color)
    h, s, l, a = c.getHsl()
    l = max(0, min(255, int(round(l + delta * 255))))
    return QColor.fromHsl(h, s, l, a).name()


def mix_color(a: str, b: str, t: float) -> str:
    """两个颜色按比例线性插值（``t``=0 得 a，=1 得 b）。

    用途见 §2.111：原版好友列表底色是**白 → 主色浅调**的横向渐变
    （逐像素：x3 ``#ffffff`` → x205 ``#daf3fa``）。只靠调亮度是做不出
    "往主色偏"的，必须真的混色，否则列表那一大片会发灰。
    """
    ca, cb = QColor(a), QColor(b)
    t = max(0.0, min(1.0, float(t)))
    return QColor(
        int(round(ca.red() + (cb.red() - ca.red()) * t)),
        int(round(ca.green() + (cb.green() - ca.green()) * t)),
        int(round(ca.blue() + (cb.blue() - ca.blue()) * t)),
    ).name()


def _relative_lum(color: str) -> float:
    """WCAG 相对亮度（0=黑，1=白）。"""
    c = QColor(color)

    def channel(value: float) -> float:
        v = value / 255.0
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    return (
        0.2126 * channel(c.red())
        + 0.7152 * channel(c.green())
        + 0.0722 * channel(c.blue())
    )


def _contrast_ratio(a: str, b: str) -> float:
    """两色的 WCAG 对比度（1.0 = 同色，21 = 黑白）。"""
    la, lb = _relative_lum(a), _relative_lum(b)
    high, low = max(la, lb), min(la, lb)
    return (high + 0.05) / (low + 0.05)


def _selection_pair(surface: str, accent: str) -> tuple[str, str]:
    """表格**选中行**的底色 + 文字色 —— 保证任何皮肤下都一眼看得出来（§2.181）。

    用户 2026-11-22：``选中的颜色对比几乎看不出来选中``（多人对话窗的用户表）。
    两条真因都在这一个函数里兜住：

    1. 原先**没有** ``QTableWidget::item:selected`` 规则 ⇒ 落到样式默认的
       ``QPalette::Highlight``，窗口没有键盘焦点时 Windows 画的是"非激活高亮"
       （近灰白），跟白底表格几乎同色；
    2. 即使显式写规则，直接拿 ``primary`` 当选中底也不够：实测
       desert（黄主色 + 米白列表）对比度只有 **1.43**、apple **1.85**、
       crystal **2.05** —— 一样"看不出来"。

    所以这里把主色往**黑**（亮底）或往**白**（暗底）线性推进，直到与列表
    底色的 WCAG 对比度 ≥ :data:`_SELECTION_CONTRAST` 再返回；文字色取
    "黑白两案里对比更高的那个"，不吃 ``_contrast()`` 那个 150 的固定阈值。
    """
    surface_lum = _relative_lum(surface)
    toward = "#000000" if surface_lum > 0.5 else "#ffffff"
    bg = accent
    t = 0.0
    while _contrast_ratio(bg, surface) < _SELECTION_CONTRAST and t < 1.0:
        t = min(1.0, t + 0.05)
        bg = mix_color(accent, toward, t)
    white, black = "#ffffff", "#1b1b1b"
    fg = white if _contrast_ratio(white, bg) >= _contrast_ratio(black, bg) else black
    return bg, fg


#: 选中行底色与列表底色的最低 WCAG 对比度。4.5 = AA 级正文标准；实测这一档
#: 在 100% 缩放下"一眼就能看出选了哪几行"，再低（3.0）desert 皮肤仍偏淡。
_SELECTION_CONTRAST = 4.5


# --------------------------------------------------------------------------
# Apple 设计语言（chrome="apple"）的样式表
# --------------------------------------------------------------------------
# 设计令牌与对比度数字见 docs/APPLE_UI_REDESIGN.md。这里只做一件事：把
# Palette 的语义色翻译成 Apple 观感的 QSS —— 平色表面、发丝线、圆角、
# 单色强调蓝、胶囊选中。**整份独立生成**，不改 classic/modern 的模板
# （那两套的像素级约束由 tests/test_theme_chrome.py 守着）。
_APPLE_QSS = Template(r"""
* {
    font-family: ${family};
    font-size: ${font_size}pt;
    outline: none;
}
QWidget {
    color: ${text};
    background-color: ${window};
}
QMainWindow, QDialog {
    background-color: ${window};
}
QLabel {
    background: transparent;
}

/* ---------- 面板 / 卡片 ---------- */
QFrame#panel, QWidget#panel {
    background-color: ${surface};
    border: 1px solid ${border};
    border-radius: 12px;
}
QFrame#toolbar {
    background-color: ${surface};
    border-bottom: 1px solid ${border};
}

/* ---------- 输入控件 ---------- */
QLineEdit, QTextEdit, QPlainTextEdit, QSpinBox, QComboBox, QDateTimeEdit {
    background-color: ${surface};
    color: ${text};
    border: 1px solid ${border};
    border-radius: 8px;
    padding: 5px 8px;
    selection-background-color: ${accent};
    selection-color: ${on_accent};
}
QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus,
QSpinBox:focus, QComboBox:focus {
    border: 1px solid ${accent};
}
QLineEdit:disabled, QTextEdit:disabled, QComboBox:disabled, QSpinBox:disabled {
    color: ${muted};
    background-color: ${fill};
    border-color: ${border};
}
QComboBox::drop-down {
    border: none;
    width: 20px;
}
QComboBox QAbstractItemView {
    background-color: ${surface};
    color: ${text};
    border: 1px solid ${border};
    border-radius: 8px;
    padding: 4px;
    outline: none;
    selection-background-color: ${accent};
    selection-color: ${on_accent};
}
QComboBox QAbstractItemView::item {
    min-height: 24px;
    padding: 2px 6px;
    color: ${text};
}

/* ---------- 按钮 ---------- */
QPushButton {
    background-color: ${surface};
    color: ${text};
    border: 1px solid ${border};
    border-radius: 8px;
    padding: 6px 14px;
    min-height: 18px;
}
QPushButton:hover {
    background-color: ${fill};
    border-color: ${border};
    color: ${text};
}
QPushButton:pressed {
    background-color: ${fill_press};
}
QPushButton:disabled {
    color: ${muted};
    background-color: ${fill};
    border-color: ${border};
}
QPushButton:flat {
    background-color: transparent;
    border: none;
    border-radius: 8px;
    padding: 4px 8px;
}
QPushButton:flat:hover {
    background-color: ${fill};
    color: ${text};
}
QPushButton:flat:pressed {
    background-color: ${fill_press};
}
QPushButton#primary {
    background-color: ${accent};
    color: ${on_accent};
    border: 1px solid transparent;
    border-radius: 8px;
    font-weight: 600;
}
QPushButton#primary:hover {
    background-color: ${accent_hover};
    color: ${on_accent};
}
QPushButton#primary:disabled {
    background-color: ${fill};
    color: ${muted};
    border-color: ${border};
}
QToolButton#primary {
    background-color: ${accent};
    color: ${on_accent};
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 6px 12px;
    font-weight: 600;
}
QToolButton#primary:hover {
    background-color: ${accent_hover};
}
QToolButton#primary::menu-indicator {
    subcontrol-origin: padding;
    subcontrol-position: right center;
    right: 4px;
    width: 10px;
}
/* 聊天窗右下那对按钮：关闭 = 文字按钮，发送 = 实心蓝胶囊（iOS 发件风格）。
   按钮所在底条固定 24px，所以 padding/min-height 要压在 20px 以内。 */
QPushButton#chatAction {
    background-color: transparent;
    color: ${accent};
    border: 1px solid transparent;
    border-radius: 7px;
    padding: 1px 8px;
    min-height: 16px;
}
QPushButton#chatAction:hover {
    background-color: ${fill};
    border-color: transparent;
    color: ${accent_hover};
}
QToolButton#chatAction {
    background-color: ${accent};
    color: ${on_accent};
    border: 1px solid transparent;
    border-radius: 7px;
    padding: 1px 8px;
    min-height: 16px;
    font-weight: 600;
}
QToolButton#chatAction:hover {
    background-color: ${accent_hover};
}
QToolButton#chatAction::menu-indicator {
    subcontrol-origin: padding;
    subcontrol-position: right center;
    right: 3px;
    width: 12px;
}
QToolButton {
    border: none;
    background: transparent;
    padding: 4px 8px;
    border-radius: 8px;
    color: ${text};
}
QToolButton:hover {
    background-color: ${fill};
}
QToolButton:pressed {
    background-color: ${fill_press};
}
QToolButton:disabled {
    color: ${muted};
}
QToolButton#editIcon, QToolButton#editIconShot {
    padding: 0px;
    border: 1px solid transparent;
    border-radius: 8px;
}
QToolButton#editIcon:hover, QToolButton#editIconShot:hover {
    background-color: ${fill_hover};
    border-color: transparent;
}
QToolButton#editIconShot::menu-indicator {
    subcontrol-origin: padding;
    subcontrol-position: right center;
    right: 1px;
    width: 8px;
}
QToolButton#editIconArrow {
    padding: 0px;
    border: none;
    border-radius: 8px;
}
QToolButton#editIconArrow:hover {
    background-color: ${fill_hover};
}
QToolButton#editIconArrow::menu-indicator {
    image: none;
    width: 0px;
    height: 0px;
}
/* 凡是 setMenu() 过的 QToolButton，Qt 都会自己再画一枚小三角 —— 统一关掉。 */
QToolButton::menu-indicator {
    image: none;
    width: 0px;
    height: 0px;
}

/* ---------- 树 / 列表 / 表格 ---------- */
QTreeWidget, QTreeView, QListWidget, QListView, QTableWidget {
    background-color: ${surface};
    alternate-background-color: ${surface};
    border: none;
}
QTableWidget {
    selection-background-color: ${table_sel_bg};
    selection-color: ${table_sel_fg};
}
QTableWidget::item:selected {
    background-color: ${table_sel_bg};
    color: ${table_sel_fg};
}
QTableWidget::item:selected:!active {
    background-color: ${table_sel_bg};
    color: ${table_sel_fg};
}
QTreeWidget#peerTree::item {
    padding-left: 0px;
    border-radius: 8px;
    background: transparent;
}
QTreeWidget::item {
    border-radius: 6px;
    padding-left: 2px;
}
QTreeWidget::item:hover, QListWidget::item:hover {
    background-color: ${fill};
}
QTreeWidget::item:selected, QListWidget::item:selected {
    background-color: ${tint};
    color: ${text};
}
QTreeWidget::branch {
    background: transparent;
}
QHeaderView::section {
    background-color: ${window};
    border: none;
    border-bottom: 1px solid ${border};
    padding: 7px 8px;
    color: ${muted};
    font-weight: 600;
}

/* ---------- 聊天窗 ---------- */
QTextEdit#chatView {
    background-color: ${surface};
    color: ${text};
    border: none;
    padding: 0;
    font-size: 12pt;
    selection-background-color: ${accent};
    selection-color: ${on_accent};
}
QWidget#chatBody {
    background-color: ${window};
    border: 1px solid ${border};
}
QToolBar#chatToolbar {
    background: ${titlebar};
    border: none;
    border-bottom: 1px solid ${border};
    padding: 0px;
    spacing: 0px;
}
QToolBar#chatToolbar QToolButton {
    padding: 0px;
    min-width: 34px;
    max-width: 34px;
    min-height: 34px;
    max-height: 34px;
    border: 1px solid transparent;
    border-radius: 9px;
}
QToolBar#chatToolbar QToolButton:hover {
    background-color: ${fill};
    border-color: transparent;
}
QToolBar#chatToolbar::separator {
    width: 1px;
    background-color: ${border};
    margin: 8px 4px;
}
QWidget#inputPanel {
    background-color: ${window};
    border: none;
}
QWidget#inputPanel QTextEdit {
    background-color: ${surface};
    color: ${text};
    border: 1px solid ${border};
    border-radius: 10px;
    padding: 5px 8px;
    font-size: 12pt;
}
QWidget#inputPanel QTextEdit:focus {
    border: 1px solid ${accent};
}
QWidget#inputPanel QToolButton#editIcon {
    padding: 0px;
    border: 1px solid transparent;
    border-radius: 7px;
}
QWidget#inputPanel QToolButton#editIcon:hover {
    background-color: ${fill_hover};
    border-color: transparent;
}
QFrame#chatFoot {
    background-color: ${window};
    border: none;
    border-top: 1px solid ${border};
}
QWidget#sidePanel {
    background-color: ${side};
    border: none;
}
QFrame#sideGutter {
    background-color: ${side};
    border: none;
}
QFrame#sideSep {
    background-color: ${border};
    border: none;
}

/* ---------- 「与多人对话」窗 / 群聊顶部图标带 ---------- */
QWidget#multiRight {
    background-color: ${side};
    border: none;
    border-left: 1px solid ${border};
}
QWidget#multiTools {
    background-color: ${window};
    border: none;
}
QWidget#multiTools QToolButton#editIcon {
    padding: 0px;
    border: 1px solid transparent;
    border-radius: 7px;
}
QWidget#multiTools QToolButton#editIcon:hover {
    background-color: ${fill_hover};
    border-color: transparent;
}
QLabel#multiSendFileLabel {
    background: transparent;
    border: none;
    color: ${text};
}
QToolButton#groupTopTool {
    background: transparent;
    border: 0px;
    padding: 0px;
    border-radius: 8px;
}
QToolButton#groupTopTool:hover {
    background-color: ${fill};
}
QToolButton#groupTopTool:pressed {
    background-color: ${fill_press};
}

/* ---------- 设置对话框 ---------- */
QDialog#settingsDialog {
    background-color: ${window};
}
QListWidget#settingsNav, QDialog#settingsDialog QListWidget#settingsNav {
    background: transparent;
    border: none;
    outline: none;
}
QListWidget#settingsNav::item {
    padding: 5px 8px;
    border-radius: 7px;
}
QWidget#settingsPage {
    background-color: ${surface};
    border: 1px solid ${border};
    border-radius: 12px;
}
QLabel#settingsPageTitle {
    color: ${text};
    font-weight: 700;
    font-size: 13pt;
    background: transparent;
    border: none;
    padding: 4px 2px;
}
QWidget#settingsForm {
    background-color: transparent;
}
QWidget#settingsForm QLabel#settingsHint {
    color: ${muted};
    font-size: 8pt;
}
QWidget#settingsForm QLabel {
    color: ${text};
}
QWidget#settingsForm QLineEdit,
QWidget#settingsForm QComboBox,
QWidget#settingsForm QSpinBox,
QWidget#settingsForm QFontComboBox,
QWidget#settingsForm QListWidget#settingsList {
    background-color: ${surface};
    color: ${text};
    border: 1px solid ${border};
    border-radius: 7px;
    padding: 3px 6px;
    min-height: 20px;
}
QWidget#settingsForm QCheckBox {
    color: ${text};
    spacing: 6px;
}
QPushButton#settingsAction {
    background-color: ${surface};
    color: ${text};
    border: 1px solid ${border};
    border-radius: 8px;
    padding: 4px 14px;
    min-height: 20px;
}
QPushButton#settingsAction:hover {
    background-color: ${fill};
}
/* 默认按钮（设置页的「确定」）：Apple 的默认操作是实心强调色 */
QPushButton#settingsAction:default {
    background-color: ${accent};
    color: ${on_accent};
    border-color: transparent;
    font-weight: 600;
}
QPushButton#settingsAction:default:hover {
    background-color: ${accent_hover};
}
QSpinBox::up-button, QDoubleSpinBox::up-button, QDateTimeEdit::up-button,
QSpinBox::down-button, QDoubleSpinBox::down-button, QDateTimeEdit::down-button {
    width: 16px;
    border: none;
    background: transparent;
    subcontrol-origin: border;
}
QSpinBox::up-button, QDoubleSpinBox::up-button, QDateTimeEdit::up-button {
    subcontrol-position: top right;
    margin: 2px 3px 0 0;
}
QSpinBox::down-button, QDoubleSpinBox::down-button, QDateTimeEdit::down-button {
    subcontrol-position: bottom right;
    margin: 0 3px 2px 0;
}
QScrollArea#settingsScroll {
    background: transparent;
    border: none;
}
QLabel#sideTitle {
    color: ${muted};
    font-size: 9pt;
}

/* ---------- 主窗口 ---------- */
QFrame#linxTitleBar {
    background-color: ${titlebar};
    border: none;
    border-bottom: 1px solid ${border};
}
QFrame#linxTitleBar[chatWindow="true"] {
    background-color: ${titlebar};
    border: none;
}
/* 顶部那条 2px 原版边框线 —— Apple 格局里不需要，调色板驱动透明。 */
QFrame#topEdge {
    background: transparent;
    border: none;
}
QLabel#linxTitleText {
    color: ${text};
    font-weight: 600;
    font-size: 10pt;
    background: transparent;
}
QFrame#linxTitleBar QToolButton {
    padding: 0px;
    border: none;
    border-radius: 6px;
}
QFrame#linxTitleBar QToolButton:hover {
    background-color: ${fill};
}
QFrame#titleSep {
    background-color: ${border};
    border: none;
}
QFrame#meHeader {
    background-color: ${surface};
    border: none;
    border-bottom: 1px solid ${border};
}
QLabel#onlineCount {
    color: ${muted};
    background: transparent;
    font-size: 8pt;
}
QLabel#meName {
    color: ${text};
    background: transparent;
    font-size: 11pt;
    font-weight: 600;
}
QFrame#meHeader QLineEdit {
    background: transparent;
    border: none;
    border-radius: 6px;
    padding: 1px 2px;
    color: ${muted};
}
QFrame#meHeader QLineEdit:focus {
    background-color: ${fill};
    color: ${text};
}
QFrame#meHeader QComboBox {
    background: transparent;
    border: none;
    padding: 0px;
    color: ${muted};
}
QComboBox#statusCombo::drop-down {
    width: 0px;
    border: none;
}
QLabel#statusArrow {
    color: ${muted};
    background: transparent;
    font-size: 8pt;
}
QFrame#noticeBar {
    background-color: ${tint};
    border: none;
    border-bottom: 1px solid ${border};
}
QLabel#noticeText {
    color: ${text};
    background: transparent;
}
QLabel#noticeText a {
    color: ${accent};
}
QToolButton#noticeClose {
    border: none;
    background: transparent;
    padding: 0px;
}
QFrame#searchBox {
    background-color: ${surface};
    border: 1px solid ${border};
    border-radius: 9px;
}
QFrame#searchBox QLineEdit {
    background: transparent;
    border: none;
    padding: 2px 0;
    color: ${text};
}
QFrame#searchBox QLineEdit:focus {
    border: none;
}
QLabel#searchIcon {
    background: transparent;
}
QLineEdit#signatureEdit {
    background: transparent;
    border: none;
    padding: 0;
    color: ${muted};
}
QFrame#iconBar {
    background: transparent;
    border: none;
}
QFrame#iconBar QToolButton, QFrame#bottomBar QToolButton {
    padding: 0px;
    border: none;
    border-radius: 9px;
    background: transparent;
}
QFrame#iconBar QToolButton:hover, QFrame#bottomBar QToolButton:hover {
    background-color: ${fill};
}
QFrame#iconBar QToolButton#iconTabActive {
    background-color: ${tint};
}
QFrame#iconBar QToolButton#iconTabActive:hover {
    background-color: ${tint};
}
QFrame#bottomBar {
    background-color: ${window};
    border: none;
    border-top: 1px solid ${border};
}
QToolButton#meButton {
    padding: 0px;
    border-radius: 22px;
}
QFrame#bottomBar QToolButton#meButton {
    padding: 0px;
    border: none;
    border-radius: 22px;
    background-color: ${accent};
}
QFrame#bottomBar QToolButton#meButton:hover {
    background-color: ${accent_hover};
}
QFrame#bottomBar QToolButton#meButton:pressed {
    background-color: ${accent_hover};
}
QToolButton#menuButton {
    padding: 3px;
    border-radius: 8px;
}
QToolButton#menuButton::menu-indicator {
    image: none;
    width: 0;
    height: 0;
}

/* ---------- 滚动条 ---------- */
QScrollBar:vertical {
    background: transparent;
    width: 8px;
    margin: 2px 1px;
}
QScrollBar::handle:vertical {
    background: ${border};
    border-radius: 3px;
    min-height: 28px;
}
QScrollBar::handle:vertical:hover {
    background: ${muted};
}
QScrollBar:horizontal {
    background: transparent;
    height: 8px;
    margin: 1px 2px;
}
QScrollBar::handle:horizontal {
    background: ${border};
    border-radius: 3px;
    min-width: 28px;
}
QScrollBar::handle:horizontal:hover {
    background: ${muted};
}
QScrollBar::add-line, QScrollBar::sub-line,
QScrollBar::add-page, QScrollBar::sub-page {
    background: none;
    border: none;
    height: 0;
    width: 0;
}

/* ---------- 菜单 / 状态栏 ---------- */
QMenuBar {
    background-color: ${surface};
    border-bottom: 1px solid ${border};
}
QMenuBar::item {
    padding: 6px 10px;
    background: transparent;
    border-radius: 6px;
}
QMenuBar::item:selected {
    background-color: ${fill};
}
QMenu {
    background-color: ${surface};
    color: ${text};
    border: 1px solid ${border};
    border-radius: 10px;
    padding: 4px;
}
QMenu::item {
    padding: 5px 22px 5px 14px;
    border-radius: 6px;
}
QMenu::item:selected {
    background-color: ${accent};
    color: ${on_accent};
}
QMenu::item:disabled {
    color: ${muted};
}
QMenu::separator {
    height: 1px;
    background: ${border};
    margin: 4px 8px;
}
QStatusBar {
    background-color: ${surface};
    border-top: 1px solid ${border};
    color: ${muted};
}

/* ---------- 其它 ---------- */
QTabWidget::pane {
    border: 1px solid ${border};
    border-radius: 10px;
    top: -1px;
    background: ${surface};
}
QTabBar::tab {
    padding: 6px 14px;
    border: none;
    background: transparent;
    color: ${muted};
    border-radius: 6px;
}
QTabBar::tab:selected {
    color: ${accent};
    background-color: ${tint};
}
QTabBar::tab:hover:!selected {
    background-color: ${fill};
}
QGroupBox {
    border: 1px solid ${border};
    border-radius: 10px;
    margin-top: 12px;
    padding-top: 10px;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 4px;
    color: ${muted};
}
QCheckBox, QRadioButton {
    spacing: 6px;
}
QCheckBox::indicator, QRadioButton::indicator {
    width: 15px;
    height: 15px;
    border: 1px solid ${border};
    border-radius: 4px;
    background: ${surface};
}
QCheckBox::indicator:hover, QRadioButton::indicator:hover {
    border-color: ${accent};
}
QCheckBox::indicator:checked {
    background-color: ${accent};
    border-color: ${accent};
}
QRadioButton::indicator {
    width: 14px;
    height: 14px;
    border-radius: 7px;
}
QRadioButton::indicator:checked {
    background-color: ${surface};
    border: 4px solid ${accent};
}
QProgressBar {
    border: none;
    border-radius: 4px;
    background-color: ${fill};
    height: 8px;
    text-align: center;
    color: ${text};
}
QProgressBar::chunk {
    background-color: ${accent};
    border-radius: 4px;
}
QToolTip {
    background-color: ${surface};
    color: ${text};
    border: 1px solid ${border};
    padding: 4px 6px;
}
QSplitter::handle {
    background-color: ${border};
}
QSplitter::handle:horizontal {
    width: 1px;
}
""")


def _build_apple_qss(p: Palette, family: str, font_size: int) -> str:
    """把调色板翻译成 Apple 设计语言的全局 QSS（令牌推导集中在这里）。"""
    light = not p.dark
    table_sel_bg, table_sel_fg = _selection_pair(p.list_bg, p.primary)
    if light:
        fill, fill_hover, fill_press = "#EFEFF4", "#E5E5EA", "#DCDCE1"
        titlebar, side = "#FBFBFD", "#F9F9FB"
    else:
        fill, fill_hover, fill_press = "#3A3A3C", "#48484A", "#545458"
        titlebar, side = "#242426", "#202022"
    tokens = {
        "family": family,
        "font_size": str(int(font_size)),
        "window": p.window_bg,
        "surface": p.panel_bg,
        "side": side,
        "titlebar": titlebar,
        "text": p.text,
        "muted": p.text_muted,
        "border": p.border,
        "accent": p.primary,
        "accent_hover": p.primary_dark,
        "on_accent": p.on_primary_c,
        "tint": p.primary_light,
        "fill": fill,
        "fill_hover": fill_hover,
        "fill_press": fill_press,
        "table_sel_bg": table_sel_bg,
        "table_sel_fg": table_sel_fg,
    }
    return _APPLE_QSS.substitute(tokens)


def build_qss(
    p: Palette, font_family: str = "", font_size: int = BASE_FONT_PT
) -> str:
    """由配色生成全局样式表。"""
    if p.is_apple:
        # Apple 皮肤的字号默认比 classic 大一档（10pt vs 9pt）：9pt 的无衬线
        # 中文在 100% 缩放下发虚，而 Apple 的正文基准是 13px。
        return _build_apple_qss(
            p,
            font_family or _default_font_family("apple"),
            max(int(font_size), 10),
        )
    family = font_family or _default_font_family()
    # ---- 圆角档位（§2.111）：radius=6 时依次 8/6/5/4/3，radius=0（原版格局）
    #      时全部退化成直角。⚠️ 收音机钮那个 7px（圆形）**不参与**这套换算。
    _r = max(0, int(p.radius))
    # ⚠️ radius=0 是"**直角**"而不是"半径 0 的圆角"，所以派生档位不能写成
    #    _r+2 —— 那会给 classic 皮肤留出 2px 圆角（实测面板角上会亮一小块）。
    r_panel = (_r + 2) if _r else 0
    r_ctl = _r
    r_flat = max(0, _r - 1)
    r_small = max(0, _r - 2)
    r_xs = max(0, _r - 3)
    # ---- 派生色（§2.34）：所有"分区色"都从调色板算，不再写死飞秋青 ----
    edge = p.sep_c
    frame_dark = p.frame_dark_c
    edge_hi = p.sep_hi_c if p.is_classic else (
        _shade(p.primary_light, 0.08) if not p.dark else _shade(p.border, 0.14)
    )
    icon_top = _shade(p.icon_bar_c, 0.03 if not p.dark else 0.05)
    icon_bottom = _shade(p.icon_bar_c, -0.05 if not p.dark else -0.04)
    tree_hover = p.primary_light if not p.dark else _shade(p.panel_bg, 0.07)
    tree_sel = _shade(tree_hover, -0.10 if not p.dark else 0.10)
    # §2.181：表格选中行 —— 单独算，保证与列表底色对比度 ≥ 4.5（别看主色就直接用，
    # desert / apple 那几套皮肤的主色在白底上几乎看不见）。
    table_sel_bg, table_sel_fg = _selection_pair(p.list_bg, p.primary)
    bottom_c = p.bottom_bar_c
    bottom_top = p.panel_bg
    bottom_1 = _shade(bottom_c, 0.12 if not p.dark else 0.03)
    bottom_2 = _shade(bottom_c, 0.07 if not p.dark else 0.02)
    icon_tab_top = _shade(p.icon_bar_c, 0.05 if not p.dark else 0.06)
    # §2.111：原版格局下"当前这一格"是**纯白铺满整块 32px**，不是浅渐变。
    tab_active = p.tab_active_c or (
        f"qlineargradient(x1:0, y1:0, x2:0, y2:1,"
        f" stop:0 {icon_tab_top}, stop:1 {p.panel_bg})"
    )
    # §2.111：原版格局下，**每条横带之间各有一条 1px 主色系刻痕**（实测
    # y100 / y123 / y156·157 / y531）。少了这几条线，三条渐变带会糊成一片 ——
    # 这是"原版看着有分量、我们看着发虚"的直接原因之一。
    # 只在 classic 下追加，modern 那段观感（白底细线、几乎看不到分隔）不动。
    classic_extra = ""
    if p.is_classic:
        classic_extra = ('\n/* ---------- 原版格局：横带之间的 1px 刻痕（§2.111） ---------- */\nQFrame#meHeader {{\n    border-bottom: 1px solid {0};\n}}\nQFrame#iconBar {{\n    border-bottom: 1px solid {1};\n}}\nQFrame#bottomBar {{\n    border-top: 1px solid {2};\n}}\n/* 左下那颗主菜单钮：原版是一枚**浅色光泽圆盘**（44px，跨两排）。\n   modern 下保持原来的方形悬停块，classic 才做成圆盘。\n   ⚠️ 选择器必须写**两级 ID**。只写 `QToolButton#meButton` 会被上面那条\n   `QFrame#bottomBar QToolButton`（ID+两个类型，特异性更高）盖成直角 +\n   无边框 —— 实测就是这么"圆盘变方块"的。 */\nQFrame#bottomBar QToolButton#meButton {{\n    padding: 0px;\n    border: 1px solid {3};\n    border-radius: 22px;\n    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,\n                stop:0 {4},\n                stop:1 {5});\n}}\nQFrame#bottomBar QToolButton#meButton:hover {{\n    border-color: {6};\n}}\n').format(edge, edge, edge, _shade(p.primary, 0.26), p.panel_bg, mix_color(p.bottom_bar_c, p.primary, 0.22), p.primary)
    return ('\n* {{\n    font-family: {0};\n    font-size: {1}pt;\n    outline: none;\n}}\nQWidget {{\n    color: {2};\n    background-color: {3};\n}}\nQMainWindow, QDialog {{\n    background-color: {4};\n}}\n\n/* ---------- 面板 ---------- */\nQFrame#panel, QWidget#panel {{\n    background-color: {5};\n    border: 1px solid {6};\n    border-radius: {7}px;\n}}\nQFrame#toolbar {{\n    background-color: {8};\n    border-bottom: 1px solid {9};\n}}\n\n/* ---------- 输入控件 ---------- */\nQLineEdit, QTextEdit, QPlainTextEdit, QSpinBox, QComboBox, QDateTimeEdit {{\n    background-color: {10};\n    border: 1px solid {11};\n    border-radius: {12}px;\n    padding: 5px 8px;\n    selection-background-color: {13};\n    selection-color: {14};\n}}\nQLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus,\nQSpinBox:focus, QComboBox:focus {{\n    border: 1px solid {15};\n}}\nQLineEdit:disabled, QTextEdit:disabled, QComboBox:disabled {{\n    color: {16};\n    background-color: {17};\n}}\nQComboBox::drop-down {{\n    border: none;\n    width: 20px;\n}}\nQComboBox QAbstractItemView {{\n    background-color: {18};\n    border: 1px solid {19};\n    selection-background-color: {20};\n    selection-color: {21};\n}}\n/* §2.34：状态下拉（combo 只有 26px 宽）的每一项要正常显示文字 ——\n   没有 min-height 时行高被压到 ~14px，文字几乎不可读。 */\nQComboBox QAbstractItemView::item {{\n    min-height: 20px;\n    padding: 2px 6px;\n    color: {22};\n}}\n\n/* ---------- 按钮 ---------- */\nQPushButton {{\n    background-color: {23};\n    border: 1px solid {24};\n    border-radius: {25}px;\n    padding: 6px 14px;\n    min-height: 18px;\n}}\nQPushButton:hover {{\n    border-color: {26};\n    color: {27};\n}}\nQPushButton:pressed {{\n    background-color: {28};\n}}\nQPushButton:disabled {{\n    color: {29};\n    border-color: {30};\n}}\nQPushButton#primary {{\n    background-color: {31};\n    color: {32};\n    border: none;\n}}\nQPushButton#primary:hover {{\n    background-color: {33};\n    color: {34};\n}}\nQPushButton#primary:disabled {{\n    background-color: {35};\n    color: {36};\n}}\n/* 原版「发送(S)」是带下拉的 split button —— QToolButton 版主色按钮 */\nQToolButton#primary {{\n    background-color: {37};\n    color: {38};\n    border: none;\n    border-radius: {39}px;\n    padding: 6px 10px;\n    font-weight: 600;\n}}\nQToolButton#primary:hover {{\n    background-color: {40};\n}}\nQToolButton#primary::menu-indicator {{\n    subcontrol-origin: padding;\n    subcontrol-position: right center;\n    right: 4px;\n    width: 10px;\n}}\n/* 聊天窗右下那两颗：「关闭(C)」「发送(S) ▾」。\n   原版就是**一对等价的系统浅灰按钮**（发送那颗右边多一个小箭头），\n   不是主色高亮 —— 所以单独一套样式，不跟着 #primary 走。\n   §2.62 原版实测：按钮框 y472..492 = **20px 高**、**直角**、\n   宋体 9pt 文字几乎顶满框 ⇒ padding 1 + min-height 16 正好 20。 */\nQPushButton#chatAction, QToolButton#chatAction {{\n    background-color: {41};\n    color: {42};\n    border: 1px solid {43};\n    border-radius: 0px;\n    padding: 1px 4px;\n    min-height: 16px;\n}}\nQPushButton#chatAction:hover, QToolButton#chatAction:hover {{\n    background-color: {44};\n    border-color: {45};\n}}\nQToolButton#chatAction::menu-indicator {{\n    subcontrol-origin: padding;\n    subcontrol-position: right center;\n    right: 3px;\n    width: 11px;\n}}\nQPushButton:flat, QToolButton {{\n    border: none;\n    background: transparent;\n    padding: 4px 8px;\n    border-radius: {46}px;\n}}\nQToolButton:hover, QPushButton:flat:hover {{\n    background-color: {47};\n}}\nQToolButton:pressed, QPushButton:flat:pressed {{\n    background-color: {48};\n    color: {49};\n}}\n/* 图标按钮（22×22 一格的小线稿图标）：**不带祖先选择器**。\n   ★★ 1.9.9 踩过：这个 objectName 有三处在用 —— 单聊窗在 ``#inputPanel`` 里、\n   「与多人对话」在 ``#multiTools`` 里、群聊窗在 ``#groupFormatBar`` 里。前两处\n   各写了一条带祖先的规则，第三处没写 ⇒ 落到上面那条通用规则的\n   padding: 4px 8px ⇒ 22×22 的按钮里 17px 图标只剩 **6×6**，渲染出来是一排\n   小点（用户原话：``红框部分做的个啥？``）。\n   ⇒ 凡是"同一类按钮散落在多块面板里"，规则就别按祖先写，按 objectName 写一条。 */\nQToolButton#editIcon {{\n    padding: 0px;\n    border: 1px solid transparent;\n    border-radius: {50}px;\n}}\nQToolButton#editIcon:hover {{\n    background-color: rgba(255, 255, 255, 160);\n    border: 1px solid {51};\n}}\n/* 截图那颗：「图标 + ▾」，比别的宽 8px（原版就是一颗带小箭头的按钮）。\n   仍然要 padding: 0px，理由同上。箭头位置照 ``#chatAction`` 那套写。 */\nQToolButton#editIconShot {{\n    padding: 0px;\n    border: 1px solid transparent;\n    border-radius: {52}px;\n}}\nQToolButton#editIconShot:hover {{\n    background-color: rgba(255, 255, 255, 160);\n    border: 1px solid {53};\n}}\nQToolButton#editIconShot::menu-indicator {{\n    subcontrol-origin: padding;\n    subcontrol-position: right center;\n    right: 1px;\n    width: 8px;\n}}\n/* 截图旁边那颗**独立的**小 ▾（§2.175/§2.176）。它和 ``#editIcon`` 是两颗\n   并列的按钮，不是 ``MenuButtonPopup`` 从图标里切出来的一块。\n   ★ 必须有这条规则：没有 objectName 规则时会落到更通用的 ``QToolButton``\n   那条（padding: 4px 8px），18px 宽的按钮内容区直接被压成 0 —— 图标整体\n   消失，界面表现就是「剪刀在、箭头不见了」。 */\nQToolButton#editIconArrow {{\n    /* ★ 1.9.37（§2.183）按钮窄到 10px 之后，那 1px 透明边框会吃掉 2px 内容区\n       （只剩 8px，图标被裁一圈）⇒ 底色变化改由 hover 的 background 表达，\n       不再用边框。别再把它加回来。 */\n    padding: 0px;\n    border: none;\n    border-radius: {54}px;\n}}\nQToolButton#editIconArrow:hover {{\n    background-color: rgba(255, 255, 255, 160);\n}}\n/* ★ 必须单独关掉系统自带的 menu-indicator：``InstantPopup`` + ``setMenu`` 会让\n   QToolButton 自己在右下角再画一枚小三角，叠在自绘的 ▾ 下面 ⇒ 6 倍放大图里\n   能看到"一个三角 + 下方一块分离的小碎片"。``image: none`` 才是真正不画。 */\nQToolButton#editIconArrow::menu-indicator {{\n    image: none;\n    width: 0px;\n    height: 0px;\n}}\n/* ⚠️ 1.9.15：1.9.14 这里曾有一条 ``QToolButton#pendingRemove``（待发送缩略图卡\n   的叉号）。群里改成"图直接插进输入框"后那张卡没了，规则一并删除。\n   教训留着：通用那条 QToolButton 规则带 padding: 4px 8px，16px 宽的按钮内容区\n   会被压成 0 —— 自己起 objectName 时**别忘了补 padding: 0px**。 */\n/* 单聊窗那颗也是同一条规则：位图 ``chat-input-3`` 在（``assets/orig`` 已按\n   版权要求清空）时退回单色 17px 图标，同样要 padding: 0px。\n   ⚠️ 宽度必须 ≥30（``MenuButtonPopup`` 要留 8~11px 给 ▾），否则图标被裁。 */\n\n/* ---------- 树 / 列表 ---------- */\n/* 好友树的底色是**横向渐变** #ffffff(x0) → #daf3fa(x205)（§2.18 在空白行\n   逐像素采样：x3=#ffffff、x110=#edf8fd、x205=#daf3fa），纵向不变。\n   ⚠️ 这个渐变的**规则本身写在 peer_tree.py 的 `_apply_tree_bg()` 里**，\n   而不是这里 —— 原因有两条：\n     1) QTreeView 真正绘制的是它的 viewport，而下面的规则只作用到\n        QTreeWidget 外层 widget 上，viewport 照样露出窗口底色（踩过）；\n     2) 控件级样式表优先级高于本表，写在那边才压得住下面这条 list_bg。\n   这里保留 list_bg 是为了别的列表（群列表 / 最近联系人 / 设置页）用。 */\nQTreeWidget, QTreeView, QListWidget, QListView, QTableWidget {{\n    background-color: {55};\n    border: none;\n    alternate-background-color: {56};\n}}\n/* ---------- 表格的选中行（§2.181）----------\n   用户 2026-11-22：`选中的颜色对比几乎看不出来选中`（多人对话窗的用户表）。\n   真因：上面这条规则里**没有** `QTableWidget::item:selected` —— 于是落到样式\n   默认的 ``QPalette::Highlight``，而窗口**没有键盘焦点**时 Windows 画的是\n   "非激活高亮"（近灰白），跟白底表格几乎同色。这里显式给成主色 + 按主色\n   亮度自动取的黑/白文字（``on_primary_c``），激活与非激活都一个样。\n   ⚠️ 不要改回 ``tree_sel``（那条是给好友树的浅色块用的，白底上等于没选中）。 */\nQTableWidget {{\n    selection-background-color: {57};\n    selection-color: {58};\n}}\nQTableWidget::item:selected {{\n    background-color: {59};\n    color: {60};\n}}\nQTableWidget::item:selected:!active {{\n    background-color: {61};\n    color: {62};\n}}\n/* 好友树的行高**写在 peer_tree.py 的 setSizeHint 里**（分组 18px / 联系人 32px）。\n   ⚠️ 不要在这里写 height —— QSS 的 height 会**覆盖** setSizeHint，\n   而且 setUniformRowHeights(True) 会让 Qt 拿第 0 行的高度当所有行的高度，\n   两者一起作用时分组行和联系人行会被拉成一样高（综合踩过，见 §2.18）。 */\nQTreeWidget#peerTree::item {{\n    /* 原版分组圆盘的最左墨迹在**窗口 x6**（= 客户区 x4）。\n       §2.19 逐像素复核：这里 padding-left 写 4px 时圆盘落到了窗口 x11，\n       **整体右偏 5px**；改成 0px 之后落在 x7（只剩 1px 残差）。\n       联系人行靠 PeerRowWidget 自己的左外边距定位，所以那边的边距\n       同步从 3px 加到 7px 来抵消这 4px（见 peer_tree.py）。 */\n    padding-left: 0px;\n    border-radius: 0px;\n    /* 行必须透明，否则会把上面那条横向渐变盖掉 */\n    background: transparent;\n}}\nQTreeWidget::item {{\n    border-radius: 0px;\n    padding-left: 2px;\n}}\nQTreeWidget::item:hover, QListWidget::item:hover {{\n    background-color: {63};\n}}\nQTreeWidget::item:selected, QListWidget::item:selected {{\n    background-color: {64};\n    color: {65};\n}}\nQTreeWidget::branch {{\n    background: transparent;\n}}\nQHeaderView::section {{\n    background-color: {66};\n    border: none;\n    border-bottom: 1px solid {67};\n    padding: 6px;\n    color: {68};\n}}\n\n/* ---------- 聊天区（原版：连续文本流 + 顶部图标条 + 右侧文件区） ---------- */\nQTextEdit#chatView {{\n    /* §2.26 像素采样：原版消息区是**纯白**（255,255,255），不是淡绿 */\n    background-color: {69};\n    border: none;\n    padding: 0;\n    /* §2.61：原版消息区是**宋体 12pt**（正文墨迹 15px），跟全局 10pt 分开 */\n    font-size: {70}pt;\n    selection-background-color: {71};\n    selection-color: {72};\n}}\n/* 无边框聊天窗：自绘 1px 边线（原版是非客户区的一条窄边框） */\nQWidget#chatBody {{\n    background-color: {73};\n    border: 1px solid {74};\n}}\n/* 原版聊天窗的快捷工具条是**薄荷绿**底（#8ce6ca，和标题栏同色系），不是白底 */\nQToolBar#chatToolbar {{\n    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,\n                stop:0 {75}, stop:1 {76});\n    border: none;\n    padding: 0px 0px;\n    spacing: 0px;\n}}\n/* 原版那 8 颗是**按 36px 等距**摆开的（首格中心在客户区 x20，之后每 36px\n   一颗，§2.19 ⑦ 逐像素实测）。图标本体 24~30px，所以按钮 36×36、图标居中，\n   格与格之间自然留出 6~11px 的空隙 —— 用 spacing 是拼不出这个节奏的，\n   原版的间距来自"固定格宽 + 居中"，不是来自 padding。 */\nQToolBar#chatToolbar QToolButton {{\n    padding: 0px;\n    min-width: 34px;\n    max-width: 34px;\n    min-height: 34px;\n    max-height: 34px;\n    border: 1px solid transparent;\n    border-radius: {77}px;\n}}\nQToolBar#chatToolbar QToolButton:hover {{\n    background-color: rgba(255, 255, 255, 130);\n    border: 1px solid {78};\n}}\nQToolBar#chatToolbar::separator {{\n    width: 1px;\n    background-color: rgba(255, 255, 255, 120);\n    margin: 4px 3px;\n}}\n/* 输入区：原版是极浅薄荷 #e8f5f1 的**一整条**（编辑工具栏 + 输入框都在里面），\n   输入框本身是纯白、没有圆角也没有边框（就是一块白色文本区）。 */\nQWidget#inputPanel {{\n    background-color: {79};\n    border: none;\n}}\nQWidget#inputPanel QTextEdit {{\n    background-color: {80};\n    border: none;\n    border-radius: 0px;\n    padding: 3px 5px;\n    /* §2.61：原版输入的文字与消息正文同号（宋体 12pt） */\n    font-size: {81}pt;\n}}\nQWidget#inputPanel QTextEdit:focus {{\n    border: none;\n}}\n/* 编辑工具栏上的小图标：原版 22px 一格、无边框 */\nQWidget#inputPanel QToolButton#editIcon {{\n    padding: 0px;\n    border: 1px solid transparent;\n    border-radius: {82}px;\n}}\nQWidget#inputPanel QToolButton#editIcon:hover {{\n    background-color: rgba(255, 255, 255, 160);\n    border: 1px solid {83};\n}}\n/* 底部按钮条：原版是薄荷绿 #78e4c6（比输入区深），「关闭/发送」压在右边 */\nQFrame#chatFoot {{\n    background-color: {84};\n    border: none;\n    border-top: 1px solid {85};\n}}\n/* 右栏：极浅绿白，不是窗口灰。\n   §2.62 分隔线由 `QFrame#sideSep` 单独画在 x344（原版位置），\n   面板自己不再带 border-left —— 否则线会落在 x334，与内容差 10px。 */\nQWidget#sidePanel {{\n    background-color: {86};\n    border: none;\n}}\nQFrame#sideGutter {{\n    background-color: {87};\n    border: none;\n}}\nQFrame#sideSep {{\n    background-color: {88};\n    border: none;\n}}\n\n/* ---------- 「与多人对话」窗（§2.148） ----------\n   用户原话：`这个和普通聊天窗大同小异啊` —— 所以这几块**直接沿用单聊窗的\n   肤色**：右栏 = 单聊窗右栏色、图标条 = 输入区那条浅薄荷色、输入框同色。\n   左侧那条 1px 竖线是原版 1364×723 截图里 x=1187 那根分隔线（#69CDAF）。 */\nQWidget#multiRight {{\n    background-color: {89};\n    border: none;\n    border-left: 1px solid {90};\n}}\nQWidget#multiTools {{\n    background-color: {91};\n    border: none;\n}}\nQWidget#multiTools QToolButton#editIcon {{\n    padding: 0px;\n    border: 1px solid transparent;\n    border-radius: {92}px;\n}}\nQWidget#multiTools QToolButton#editIcon:hover {{\n    background-color: rgba(255, 255, 255, 160);\n    border: 1px solid {93};\n}}\n/* 「发送文件」在原版是**纯文字标签**（没有边框），别跟着按钮一起描边 */\nQLabel#multiSendFileLabel {{\n    background: transparent;\n    border: none;\n    color: {94};\n}} \n\n/* ---------- 群聊窗顶部图标带（§2.149） ----------\n   ★★ 这里的 ``padding: 0px`` 是**必须的**，不是抄漏的顺手一笔：\n   通用规则里那条 ``padding: 4px 8px`` 会把 28×28 的彩色图标压成\n   **16×14** 的墨迹（34×38 的按钮里只剩一个小点，用户看到的"图标都是些什么\n   玩意儿"就是这个）。实测：只有 border/background 时 16×14，补上\n   padding: 0px 后 24×19 —— 同一份图元、同一个按钮尺寸。\n   ⇒ 凡**自绘 QToolButton**（顶部图标带这种）都必须在自己的规则里写\n   padding: 0px，否则图标凭空缩水一半。\n   ⚠️ 本串是 f-string：注释里**不能**出现花括号，写成 ``padding: 4px 8px``\n   会被当表达式求值（刚踩过：NameError: name \'padding\' is not defined）。 */\nQToolButton#groupTopTool {{\n    background: transparent;\n    border: 0px;\n    padding: 0px;\n    border-radius: {95}px;\n}}\nQToolButton#groupTopTool:hover {{\n    background-color: rgba(255, 255, 255, 160);\n}}\nQToolButton#groupTopTool:pressed {{\n    background-color: rgba(255, 255, 255, 220);\n}}\n\n/* ---------- 设置对话框（原版：左侧 12 项图标竖排导航 + 右侧蓝框标题页） ---------- */\n/* 原版整窗是浅蓝灰、页面是白、标题条是"蓝字 + 蓝框 + 浅蓝渐变"。\n   这里跟着皮肤走：浅蓝换成 {96} 系，蓝框用 {97}。 */\nQDialog#settingsDialog {{\n    background-color: {98};\n}}\nQDialog#settingsDialog QListWidget#settingsNav {{\n    background: transparent;\n    border: none;\n    outline: none;\n}}\nQWidget#settingsPage {{\n    background-color: {99};\n    border: 1px solid {100};\n}}\nQLabel#settingsPageTitle {{\n    color: {101};\n    font-weight: 700;\n    font-size: 11pt;\n    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,\n                stop:0 #ffffff, stop:1 {102});\n    border: 1px solid {103};\n    border-radius: {104}px;\n    padding: 3px 8px;\n}}\nQWidget#settingsForm {{\n    background-color: {105};\n}}\nQWidget#settingsForm QLabel#settingsHint {{\n    color: {106};\n    font-size: 8pt;\n}}\nQWidget#settingsForm QLabel {{\n    color: {107};\n}}\nQWidget#settingsForm QLineEdit,\nQWidget#settingsForm QComboBox,\nQWidget#settingsForm QSpinBox,\nQWidget#settingsForm QFontComboBox,\nQWidget#settingsForm QListWidget#settingsList {{\n    background-color: {108};\n    color: {109};\n    border: 1px solid {110};\n    border-radius: {111}px;\n    padding: 2px 5px;\n    min-height: 20px;\n}}\nQWidget#settingsForm QCheckBox {{\n    color: {112};\n    spacing: 6px;\n}}\nQPushButton#settingsAction {{\n    background-color: {113};\n    color: {114};\n    border: 1px solid {115};\n    border-radius: {116}px;\n    padding: 4px 14px;\n    min-height: 20px;\n}}\nQPushButton#settingsAction:hover {{\n    background-color: {117};\n    border-color: {118};\n}}\nQScrollArea#settingsScroll {{\n    background: transparent;\n    border: none;\n}}\nQLabel#sideTitle {{\n    color: {119};\n    /* §2.61：原版「对方资料(…)」墨迹 11px，是"小一号"而不是"小两号" */\n    font-size: 9pt;\n}}\n\n/* ---------- 主窗口（原版：标题栏 / 个人资料区 / 提示条 / 搜索 / 图标行 / 好友列表 / 底排） ---------- */\n/* 自绘标题栏：原版是薄荷绿竖向渐变，高 20px，左侧深色粗体标题。 */\nQFrame#linxTitleBar {{\n    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,\n                stop:0 {120}, stop:1 {121});\n    border: none;\n}}\n/* 聊天窗那条标题栏**不能用主窗的端点**：主窗标题栏只有 20px，渐变整个压在\n   20px 里；聊天窗的是 40px，而且要和下面 40px 的工具条连成**一整块 80px 的\n   连续渐变**（§2.19 ⑦ 逐像素实测 y2..y82 无跳变）。\n   §2.34：端点改走调色板（原先写死飞秋青实测值，切皮肤时这条不跟着换）。 */\nQFrame#linxTitleBar[chatWindow="true"] {{\n    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,\n                stop:0 {122}, stop:1 {123});\n    border: none;\n}}\n/* 窗口最上面那 2px 边框线。§2.34：改为调色板的 border + 提亮档\n   （原先写死飞秋青的 #4b927a/#9decd1，切皮肤不跟着换）。 */\nQFrame#topEdge {{\n    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,\n                stop:0.0 {124}, stop:0.49 {125},\n                stop:0.5 {126}, stop:1.0 {127});\n    border: none;\n}}\nQLabel#linxTitleText {{\n    color: {128};\n    font-weight: 700;\n    /* 10pt：§2.19 逐像素量原版「飞秋2013正式版」的墨迹宽 97px / 高 12px，\n       9pt 时我们只有 88px / 11px（整整窄 9px，肉眼能看出"字小一圈"）。 */\n    font-size: 10pt;\n    background: transparent;\n}}\nQFrame#linxTitleBar QToolButton {{\n    padding: 0px;\n    border: none;\n    border-radius: {129}px;\n}}\nQFrame#linxTitleBar QToolButton:hover {{\n    background-color: rgba(255, 255, 255, 90);\n}}\n/* 标题栏里那两条竖分隔线。§2.19 逐像素量过：原版是**比背景暗**的一条\n   （客户区 y9 处 #70d7b4，比两侧的 #6de2bb 暗约 11 个 G），不是亮线。\n   以前写成半透明白（rgba(255,255,255,110)），在薄荷绿底上正好反了 ——\n   原版是"刻痕"，复写版成了"高光"。 */\nQFrame#titleSep {{\n    background-color: {130};\n    border: none;\n}}\n/* 原版是位图皮肤：资料区是一整块上下渐变的薄荷绿，没有分隔线。 */\nQFrame#meHeader {{\n    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,\n                stop:0 {131}, stop:1 {132});\n    border: none;\n}}\nQLabel#meName {{\n    color: {133};\n    background: transparent;\n    /* §2.61：原版资料区昵称是粗体、比正文大一档（墨迹 14px） */\n    font-size: 11pt;\n    font-weight: 700;\n}}\n/* 资料区的签名框：原版那儿**没有框、没有底色**，直接就是一行字\n   （§2.19 实测：签名 ink 起于客户区 x64，和上面「在线」行**左对齐**）。\n   默认 QLineEdit 的 `padding: 5px 8px` + 1px 边框会把文字右推 9px，\n   所以这里内外边距都清成 0。 */\nQFrame#meHeader QLineEdit {{\n    background: transparent;\n    border: none;\n    border-radius: {134}px;\n    padding: 0px;\n    color: {135};\n}}\nQFrame#meHeader QLineEdit:focus {{\n    background-color: rgba(255, 255, 255, 150);\n    color: {136};\n}}\nQFrame#meHeader QComboBox {{\n    background: transparent;\n    border: none;\n    padding: 0px;\n    color: {137};\n}}\n/* ★ 关掉 QComboBox 自带的箭头：原版那个 ▾ 是**独立的符号**\n   （客户区 x105..111），而 Qt 画在这里的箭头在浅色渐变上根本看不见\n   （§2.19 实测：整行 x100..117 一个墨点都没有）。改由 statusArrow 承担。 */\nQComboBox#statusCombo::drop-down {{\n    width: 0px;\n    border: none;\n}}\n/* 原版「在线」右边那个 ▾（客户区 x105..111，宽 7px）。 */\nQLabel#statusArrow {{\n    color: {138};\n    background: transparent;\n    font-size: 8pt;\n}}\n\n/* 提示条：原版是**淡黄底 + 深红"提示:" + 纯红下划线链接** + 右侧小叉。 */\nQFrame#noticeBar {{\n    background-color: {139};\n    border: none;\n}}\nQLabel#noticeText {{\n    color: {140};\n    background: transparent;\n}}\nQLabel#noticeText a {{\n    color: {141};\n}}\nQToolButton#noticeClose {{\n    border: none;\n    background: transparent;\n    padding: 0px;\n}}\n\n/* 搜索框：原版是整行**纯白**底 + 圆角细边。\n   §2.19 逐像素取样：框内三点都是 (255,255,255)，不是 #f8f8f8 ——\n   以前那个 #f8f8f8 让整行的平均色差白了 7 个色阶。 */\nQFrame#searchBox {{\n    background-color: {142};\n    border: 1px solid {143};\n    border-radius: {144}px;\n}}\nQFrame#searchBox QLineEdit {{\n    background: transparent;\n    border: none;\n    padding: 2px 0;\n    color: {145};\n}}\nQFrame#searchBox QLineEdit:focus {{\n    border: none;\n}}\n/* 放大镜那个 QLabel：全局 QSS 给所有 QWidget 铺了 window_bg，\n   不显式透明的话会在白底上压出一个**浅灰方块**（§2.19 实测：\n   复写版 x7..20 整块都是 180~245 的灰，原版那儿只有放大镜本身）。 */\nQLabel#searchIcon {{\n    background: transparent;\n}}\n\n/* ★ §2.21：上面那个坑其实**每个 QLabel 都有** —— 全局 `QWidget` 规则会把\n   window_bg 铺到所有 QLabel 上，而原版每一行文字（在线数、个性签名…）都是\n   **直接画在渐变底上**的，没有任何色块。以前只给放大镜单独补过，于是资料区\n   的「在线数:N」「请输入个性签名」在渐变上各压出一块浅色方块。\n   这里统一成"QLabel 一律透明"；有自己背景的（settingsPageTitle / meName /\n   noticeText…）走的是 ID 选择器，特异性更高，不受这条影响。\n   注意必须排在 `QWidget` 那条**之后**（同为类型选择器，靠先后定胜负）。 */\nQLabel {{\n    background: transparent;\n}}\n/* 个性签名同样是**写在渐变上的一行字**（点击可编辑，但没有输入框外观）。 */\nQLineEdit#signatureEdit {{\n    background: transparent;\n    border: none;\n    padding: 0;\n}}\n\n/* 图标行的背景是**垂直渐变**（§2.18 逐像素实测：y128 #d1f3e8 → y157 #bceddd），\n   不是纯色 —— 写死一个 mid 值会和原版差一截。\n   左右各一条薄荷绿边线（§2.19 实测：整行 y126..533 的两侧都是恒定 `#89e8c8`，\n   左边 1px、右边 4px），4 格图标正好落在中间那 200px 里。 */\nQFrame#iconBar {{\n    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,\n                                stop:0 {146}, stop:1 {147});\n    border-left: 1px solid {148};\n    border-right: 4px solid {149};\n    border-top: none;\n    border-bottom: none;\n}}\n/* ★ 凡是 `setMenu()` 过的 QToolButton，Qt 都会在它**右下角**再画一个小箭头\n   （`ToolButtonHasMenu` 指示器）。原版没有这个东西 —— 而它在浅色底上极显眼：\n   主菜单那颗大圆钮右下角会多一个黑色小钩、标题栏气泡图标会变成一个"圆角框+下箭头"。\n   （§2.19 踩过：一度以为是位图抠错了，其实是这个指示器盖在上面。） */\nQToolButton::menu-indicator {{\n    image: none;\n    width: 0px;\n    height: 0px;\n}}\n/* 图标行/底排的按钮必须**零内边距**：全局 QToolButton 有 padding 4px 8px，\n   会把 22px 的按钮挤到只剩 6px 画图标，图标看着就"缩水"了。 */\nQFrame#iconBar QToolButton, QFrame#bottomBar QToolButton {{\n    padding: 0px;\n    border: none;\n    border-radius: 0px;\n}}\n/* 原版图标行**只有当前激活的那一格**铺一层浅色底：\n   垂直渐变 #dff6f0 → #ffffff（逐像素采样，工具 tools/extract_icons.py\n   会同步输出 tab-active-bg.png，值不匹配时以那张图为准）。 */\nQFrame#iconBar QToolButton#iconTabActive {{\n    background: {150};\n}}\n/* 底排同样是垂直渐变（§2.18 实测 y534 #ffffff → y540 #fafdfc → y600 #c9eee8），\n   最后一行 y603 是 1px `#78e4c6`、y604 是窗口底边线 `#4b927a`（§2.19 复核）。\n   所以渐变最后一档直接给 `#78e4c6`（那一档只落在最后一行上），\n   再用 border-bottom 画窗口底边。 */\nQFrame#bottomBar {{\n    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,\n                                stop:0 {151}, stop:0.09 {152},\n                                stop:0.39 {153}, stop:0.7 {154},\n                                stop:0.986 {155}, stop:1 {156});\n    border: none;\n    border-bottom: 1px solid {157};\n}}\nQToolButton#meButton {{\n    padding: 2px 6px;\n    border-radius: {158}px;\n    font-weight: 600;\n    color: {159};\n}}\nQToolButton#menuButton {{\n    padding: 3px;\n    border-radius: {160}px;\n}}\nQToolButton#menuButton::menu-indicator {{\n    image: none;\n    width: 0;\n}}\n\n/* ---------- 滚动条 ---------- */\nQScrollBar:vertical {{\n    background: transparent;\n    width: 10px;\n    margin: 2px;\n}}\nQScrollBar::handle:vertical {{\n    background: {161};\n    border-radius: {162}px;\n    min-height: 30px;\n}}\nQScrollBar::handle:vertical:hover {{\n    background: {163};\n}}\nQScrollBar:horizontal {{\n    background: transparent;\n    height: 10px;\n    margin: 2px;\n}}\nQScrollBar::handle:horizontal {{\n    background: {164};\n    border-radius: {165}px;\n    min-width: 30px;\n}}\nQScrollBar::add-line, QScrollBar::sub-line,\nQScrollBar::add-page, QScrollBar::sub-page {{\n    background: none;\n    border: none;\n    height: 0;\n    width: 0;\n}}\n\n/* ---------- 菜单 / 状态栏 ---------- */\nQMenuBar {{\n    background-color: {166};\n    border-bottom: 1px solid {167};\n}}\nQMenuBar::item {{\n    padding: 6px 10px;\n    background: transparent;\n    border-radius: {168}px;\n}}\nQMenuBar::item:selected {{\n    background-color: {169};\n}}\nQMenu {{\n    background-color: {170};\n    border: 1px solid {171};\n    border-radius: {172}px;\n    padding: 2px;\n}}\nQMenu::item {{\n    /* 行高对齐原版（§2.72）：原版菜单项**间距 24px**、文字左缩进约 19px、\n       分隔线只在前 6 项之间且两端留 6px。以前是 6px/24px/6px/20px + 4px 容器\n       内边距，行长 30px，比原版松一大截。 */\n    padding: 4px 20px 4px 16px;\n    border-radius: {173}px;\n}}\nQMenu::item:selected {{\n    background-color: {174};\n    color: {175};\n}}\nQMenu::separator {{\n    height: 1px;\n    background: {176};\n    margin: 2px 6px;\n}}\nQStatusBar {{\n    background-color: {177};\n    border-top: 1px solid {178};\n    color: {179};\n}}\n\n/* ---------- 其它 ---------- */\nQTabWidget::pane {{\n    border: 1px solid {180};\n    border-radius: {181}px;\n    top: -1px;\n}}\nQTabBar::tab {{\n    padding: 6px 16px;\n    border: none;\n    background: transparent;\n    color: {182};\n    border-top-left-radius: {183}px;\n    border-top-right-radius: {184}px;\n}}\nQTabBar::tab:selected {{\n    color: {185};\n    background-color: {186};\n}}\nQTabBar::tab:hover:!selected {{\n    background-color: {187};\n}}\nQGroupBox {{\n    border: 1px solid {188};\n    border-radius: {189}px;\n    margin-top: 12px;\n    padding-top: 10px;\n}}\nQGroupBox::title {{\n    subcontrol-origin: margin;\n    left: 10px;\n    padding: 0 4px;\n    color: {190};\n}}\nQCheckBox, QRadioButton {{\n    spacing: 6px;\n}}\nQCheckBox::indicator, QRadioButton::indicator {{\n    width: 15px;\n    height: 15px;\n    border: 1px solid {191};\n    border-radius: {192}px;\n    background: {193};\n}}\nQCheckBox::indicator:checked {{\n    background-color: {194};\n    border-color: {195};\n}}\n/* ★ 1.8.21：单选钮必须单独一条 —— 上面那条是给**复选框**的（方角 3px），\n   Qt 的 `QRadioButton::indicator` 会一并吃下它，于是三个身份单选钮长得跟\n   复选框一模一样，而且**没有 `:checked` 规则** ⇒ 选中了也毫无视觉变化。\n   用户实测「管理成员」前那个密码框："单选钮选不动"（其实状态变了、只是看不出来）。\n   这里改回圆形，并用填色表示选中。 */\nQRadioButton::indicator {{\n    width: 13px;\n    height: 13px;\n    border: 1px solid {196};\n    border-radius: 7px;\n    background: {197};\n}}\nQRadioButton::indicator:hover {{\n    border-color: {198};\n}}\nQRadioButton::indicator:checked {{\n    background-color: {199};\n    border: 1px solid {200};\n    border-radius: 7px;\n}}\nQProgressBar {{\n    border: none;\n    border-radius: {201}px;\n    background-color: {202};\n    height: 8px;\n    text-align: center;\n}}\nQProgressBar::chunk {{\n    background-color: {203};\n    border-radius: {204}px;\n}}\nQToolTip {{\n    background-color: {205};\n    color: {206};\n    border: 1px solid {207};\n    padding: 4px 6px;\n}}\nQSplitter::handle {{\n    background-color: {208};\n}}\nQSplitter::handle:horizontal {{\n    width: 1px;\n}}\n{209}').format(family, font_size, p.text, p.window_bg, p.window_bg, p.panel_bg, p.border, r_panel, p.panel_bg, p.border, p.panel_bg, p.border, r_ctl, p.primary, p.on_primary_c, p.primary, p.text_muted, p.window_bg, p.panel_bg, p.border, p.primary_light, p.text, p.text, p.panel_bg, p.border, r_ctl, p.primary, p.primary, p.primary_light, p.text_muted, p.border, p.primary, p.on_primary_c, p.primary_dark, p.on_primary_c, p.border, p.text_muted, p.primary, p.on_primary_c, r_ctl, p.primary_dark, p.panel_bg, p.text, p.border, p.primary_light, p.primary, r_flat, p.primary_light, p.primary_light, p.primary_dark, r_xs, p.border, r_xs, p.border, r_xs, p.list_bg, p.list_bg, table_sel_bg, table_sel_fg, table_sel_bg, table_sel_fg, table_sel_bg, table_sel_fg, tree_hover, tree_sel, p.peer_fg_c, p.window_bg, p.border, p.text_muted, p.chat_view_c, MESSAGE_FONT_PT, p.primary, p.on_primary_c, p.window_bg, p.border, p.chat_tool_c, p.chat_tool_c2, r_xs, p.border, p.chat_edit_c, p.panel_bg, INPUT_FONT_PT, r_xs, p.border, p.chat_foot_c, p.border, p.chat_side_c, p.chat_side_c, p.border, p.chat_side_c, p.border, p.chat_edit_c, r_xs, p.border, p.text, r_xs, p.window_bg, p.primary, p.window_bg, p.panel_bg, p.border, p.primary_dark, p.primary_light, p.primary, r_xs, p.panel_bg, p.text_muted, p.text, p.panel_bg, p.text, p.border, r_xs, p.text, p.panel_bg, p.text, p.border, r_xs, p.primary_light, p.primary, p.text_muted, p.title_a, p.title_b, p.title_a, p.title_b, frame_dark, frame_dark, edge_hi, edge_hi, p.on_title_c, r_xs, edge, p.profile_a, p.profile_b, p.text, r_xs, p.text_muted, p.text, p.text, p.text, p.notice_bg_c, p.notice_fg_c, p.notice_link_c, p.panel_bg, p.border, r_xs, p.text, icon_top, icon_bottom, edge, edge, tab_active, bottom_top, bottom_1, bottom_2, bottom_2, bottom_c, edge_hi, edge, r_small, p.text, r_small, p.border, r_flat, p.text_muted, p.border, r_flat, p.panel_bg, p.border, r_flat, p.primary_light, p.panel_bg, p.border, r_xs, r_xs, p.primary_light, p.primary_dark, p.border, p.panel_bg, p.border, p.text_muted, p.border, r_ctl, p.text_muted, r_ctl, r_ctl, p.primary_dark, p.primary_light, p.window_bg, p.border, r_ctl, p.text_muted, p.border, r_xs, p.panel_bg, p.primary, p.primary, p.border, p.panel_bg, p.primary, p.primary, p.primary, r_small, p.window_bg, p.primary, r_small, p.panel_bg, p.text, p.border, p.border, classic_extra)


#: 当前生效的界面格局（``classic`` / ``modern`` / ``apple``）。``content_font``
#: 和 ``_default_font_faces`` 这类不接 ThemeState 的调用点靠它挑字体族 ——
#: 由 :func:`apply_global_font` 在每次换肤时写入。
_ACTIVE_CHROME = ""


def set_active_chrome(chrome: str) -> None:
    """记录当前界面格局（只认三个合法值，其它回退 ``modern``）。"""
    global _ACTIVE_CHROME
    _ACTIVE_CHROME = chrome if chrome in ("classic", "modern", "apple") else "modern"


def _font_faces(chrome: str = "") -> list[str]:
    """按平台 + 界面格局挑界面字体族列表。

    * ``apple``：**系统 UI 无衬线**（Segoe UI Variable / 微软雅黑 UI、苹方、
      Noto Sans CJK），和 Apple 的 SF Pro / PingFang 观感对齐；不关抗锯齿。
    * 其它格局：**宋体在前**（§2.61 原版点阵），保持 classic/modern 的现有观感。
    """
    import sys

    mode = chrome or _ACTIVE_CHROME
    if mode == "apple":
        if sys.platform.startswith("win"):
            return [
                "Segoe UI Variable Text",
                "Microsoft YaHei UI",
                "Segoe UI",
                "Microsoft YaHei",
            ]
        if sys.platform == "darwin":
            return ["SF Pro Text", "PingFang SC", "Helvetica Neue"]
        return [
            "Inter",
            "Noto Sans CJK SC",
            "Noto Sans SC",
            "Source Han Sans SC",
            "DejaVu Sans",
        ]

    if sys.platform.startswith("win"):
        return ["SimSun", "Tahoma"]
    if sys.platform == "darwin":
        return ["PingFang SC", "Helvetica Neue"]
    # Linux/BSD：没有宋体，也不该关抗锯齿。挑常见的中文字体，最后兜底 DejaVu。
    return [
        "Noto Sans CJK SC",
        "Noto Sans SC",
        "Source Han Sans SC",
        "WenQuanYi Micro Hei",
        "WenQuanYi Zen Hei",
        "Droid Sans Fallback",
        "DejaVu Sans",
    ]


def _default_font_faces() -> list[str]:
    """按平台挑一组界面字体**族名**（给 ``QFont.setFamilies`` 用的列表）。

    ★ **宋体在前**（§2.61）。原版飞秋是 Delphi/VCL，中文系统上 VCL 的默认
    FaceName 就是「宋体」—— 所以原版界面上**连数字和英文都是宋体**（等宽、
    带衬线感），不是 Tahoma。以前我们把 Tahoma 排在前面，结果消息区、好友树
    里的 ``LinX.zip``、``172.23.239.14`` 全落成无衬线，跟原版混排两种字形，
    这正是用户说的"又小又丑"的一半原因（另一半是字号，见 :func:`apply_global_font`）。

    宋体在 12px(9pt) 及以上带**内嵌点阵** ⇒ 中文点阵化、零抗锯齿，正是原版
    那种"方硬"的字（实测 ``tools/font_lab.py --metrics`` 灰阶像素 0.0%）。

    实际字体族由 :func:`_font_faces` 按当前格局决定（``apple`` 走系统 UI 字体）。
    """
    return _font_faces(_ACTIVE_CHROME)


def _default_font_family(chrome: str = "") -> str:
    """同上的 **CSS** 写法（给 QSS 的 ``font-family`` 用）。"""
    faces = [
        f'"{f}"' if " " in f else f for f in _font_faces(chrome)
    ]
    return ", ".join([*faces, "sans-serif"])


def apply_global_font(app, family: str = "", size: int = BASE_FONT_PT,
                      chrome: str = "") -> None:
    """把界面字体设成**原版那样的单色点阵**（§2.21），字号按 §2.61 放大。

    原版界面上的每个字都是 GDI ``TextOut`` 画的，而 GDI 默认**不做抗锯齿**，
    所以中文是宋体的内嵌点阵、西文是同一套宋体字模，一概没有灰边。复写版走
    Qt/DirectWrite，默认给每个字抹一圈灰 —— 这就是"偏细偏灰"的根因。三件事
    必须一起做：

    1. **字体族宋体优先**（见 :func:`_default_font_faces`）：原版连数字/英文
       都是宋体，不是 Tahoma。
    2. **``QFont.NoAntialias``（仅 Windows）**。中文靠宋体点阵解决了，西文
       还得靠它 —— 不加这一项西文抗锯齿率 76.7%，加上就是 0.0%。
       ⚠️ **Linux/macOS 反过来**：那边没有宋体点阵，关掉抗锯齿只会更丑，
       所以显式 ``PreferAntialias``。
    3. **字号 ≥9pt**：宋体的点阵只覆盖 12px 及以上，SimSun 8pt(11px) 没有
       点阵可用，抗锯齿率反而飙到 75%。

    ``chrome="apple"`` 时整条策略反过来：用系统 UI 无衬线字体、所有平台
    都开抗锯齿（Apple 的字就是灰阶平滑的），见 :func:`_font_faces`。

    实测对照（``tools/font_lab.py --metrics``）::

        变体                        中文灰阶   西文灰阶
        Microsoft YaHei UI 9pt      64.4%      74.8%   ← 2026-10 之前
        SimSun 9pt                  0.0%       0.0%    ← 换宋体
        SimSun 9pt + NoAntialias    0.0%       0.0%    ← 加固（Windows）
        SimSun 8pt(11px)            75.2%      73.7%   ← 字号踩坑
    """
    import sys

    set_active_chrome(chrome)
    apple = _ACTIVE_CHROME == "apple"
    font = QFont()
    if family:
        # 用户自定义字体：可能是 QSS 风格的一串，取第一个族名即可
        font.setFamily(family.split(",")[0].strip().strip('"'))
    else:
        font.setFamilies(_font_faces(_ACTIVE_CHROME))
    font.setPointSize(size)
    if apple:
        style = QFont.StyleStrategy.PreferAntialias
    else:
        style = (
            QFont.StyleStrategy.NoAntialias
            if sys.platform.startswith("win")
            else QFont.StyleStrategy.PreferAntialias
        )
    font.setStyleStrategy(style)
    app.setFont(font)


def content_font(size: int = MESSAGE_FONT_PT) -> QFont:
    """聊天消息区 / 输入框用的字体对象（比界面基准字号大一号）。

    ⚠️ 必须用 ``setFont`` / ``document().setDefaultFont`` 落到控件上，
    **不能只靠 QSS**：全局那条 ``* {{font-size: 10pt}}`` 会盖住控件字体。
    """
    import sys

    apple = _ACTIVE_CHROME == "apple"
    font = QFont()
    font.setFamilies(_font_faces(_ACTIVE_CHROME))
    font.setPointSize(size)
    if apple:
        style = QFont.StyleStrategy.PreferAntialias
    else:
        style = (
            QFont.StyleStrategy.NoAntialias
            if sys.platform.startswith("win")
            else QFont.StyleStrategy.PreferAntialias
        )
    font.setStyleStrategy(style)
    return font


# --------------------------------------------------------------------------
# 状态色
# --------------------------------------------------------------------------

#: 用户状态 -> 指示灯颜色（在线绿色，离开黄色，隐身灰色）。
#: 1.10.18 统一成 Apple 系统色（#34C759 绿 / #FF9F0A 橙 / #FF453A 红 /
#: #5E5CE6 靛 / #8E8E93 灰）—— 这些只做圆点指示，不承担文字信息。
ABSENCE_COLORS: dict[int, str] = {
    0x00: "#34C759",
    0x01: "#FF9F0A",
    0x02: "#FF9F0A",
    0x03: "#FF453A",
    0x04: "#FF453A",
    0x05: "#FF9F0A",
    0x06: "#FF9F0A",
    0x07: "#5E5CE6",
    0x08: "#34C759",
    0x09: "#8E8E93",
}


def absence_color(absence: int) -> str:
    return ABSENCE_COLORS.get(absence, "#9e9e9e")


@dataclass
class ThemeState:
    """当前主题（皮肤 + 字体），UI 各部件共享同一份。"""

    palette: Palette = field(default_factory=lambda: SKINS[DEFAULT_SKIN])
    font_family: str = ""
    font_size: int = 9

    def qss(self) -> str:
        return build_qss(self.palette, self.font_family, self.font_size)
