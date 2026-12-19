# LinX UI 重新设计（Apple 设计语言）

> 方法：`@skill:apple-design` 的 **Design improvement mode**（先落地设计令牌，再改代码，最后回头挑刺）。
> 发布版本 1.10.18。
> 回滚备份：`backup/1.10.17-pre-apple-ui` 标签 + `_backup/apple_ui_redesign_20261219_114313/`（源码 zip 与双平台安装包）。

---

## 1. 先站稳：这是个什么产品

| 项 | 内容 |
| --- | --- |
| 产品 | **LinX（邻讯）** —— 局域网即时通讯，IPMSG / 飞鸽 / 飞秋协议兼容；Windows / Linux 桌面 |
| 用户 | 中文办公室里的普通同事（不是极客）：财务、客服、行政，每天开着主面板贴在屏幕边上 |
| 主面板的唯一职责 | **一眼看清谁在线，然后一下点到人**（205×605 的常驻窄条） |
| 聊天窗的职责 | 连续消息流 + 发文件，不打断工作 |
| 约束 | 协议、功能、菜单项、快捷键、i18n 全不动；只重做**视觉与材质语言** |

设计论点（thesis）：**「安静的纸面 + 唯一一抹系统蓝」**。让人记住的一件事是**圆形首字母头像**——
每个同事是一枚稳定的主题色圆片，取代飞秋时代人人一样的橙色光泽小人。

---

## 2. 令牌（token system）

所有颜色都落到 `Palette` 的语义字段里（`linx/ui/theme.py`），**不再有写死的界面色**。
数字均为 WCAG 相对亮度算出的对比度。

### 2.1 浅色（默认 `apple_light`）

| 角色 | 值 | 对比度（对所在底） |
| --- | --- | --- |
| 窗口底 `window_bg` | `#F5F5F7` | — |
| 内容面 `panel_bg` | `#FFFFFF` | — |
| 填充/悬停 `fill` | `#EFEFF4`（悬停 `#E5E5EA`，按下 `#DCDCE1`） | 仅作底 |
| 发丝线 `border` | `#D8D8DC` | 非文字分隔 |
| 主文字 `text` | `#1D1D1F` | 白底 **16.83** / 窗底 15.46 / 选中底 14.76 |
| 次要文字 `text_muted` | `#636366` | 白底 **5.99** / 窗底 5.50 / 选中底 5.25 |
| 强调蓝 `primary` | `#0071E3`（按下/悬停 `#005BB5`） | 白字压底 **4.70**；自身在白底 4.70 |
| 选中/胶囊浅底 `primary_light` | `#E8F1FC` | 与白底 1.14（仅作底），其上文字 14.76 |
| 徽标红 `accent` | `#D70015` | 白字 **5.38** |
| 状态点 | 绿 `#34C759` / 橙 `#FF9F0A` / 红 `#FF453A` / 靛 `#5E5CE6` / 灰 `#8E8E93` | 仅圆点指示，不承载文字 |

### 2.2 深色（`apple_dark`）

| 角色 | 值 | 对比度 |
| --- | --- | --- |
| 窗口底 | `#1C1C1E` | — |
| 内容面 | `#2C2C2E`（填充 `#3A3A3C`） | — |
| 发丝线 | `#48484A` | — |
| 主文字 | `#F5F5F7` | 窗底 **15.63** / 面 12.80 |
| 次要文字 | `#AEAEB2` | 窗底 **7.69** / 面 6.30 |
| 强调蓝 | `#409CFF`（悬停 `#66B2FF`） | 窗底 **6.01** / 面 **4.92** |
| 主色上的字 | `#0B1220`（深色字） | `#409CFF` 上 **6.67**（白字只有 2.83，不够） |
| 选中底 | `#14385A` | 其上主文字 11.06 / 次要 5.45 |
| 徽标红 | `#CC2E24` | 白字 **5.27** |

> 依据：`color.md › Best practices` ——“Avoid using the same color to mean different things.”
> 以及 `dark-mode.md › Dark Mode colors`：“make sure the contrast ratio between colors is no lower than 4.5:1.”
> 这里只有**一个强调色**（系统蓝）：主按钮、当前视图、链接、选中指示全走它；红只给未读徽标与警示。

### 2.3 字体

| 用途 | 字体栈 | 字号 |
| --- | --- | --- |
| 界面（Win） | `Segoe UI Variable Text` → `Microsoft YaHei UI` → `Segoe UI` | 基准 **10pt（≈13px）**，Apple 格局不再用 9pt 宋体点阵 |
| 界面（macOS） | `SF Pro Text` → `PingFang SC` | 10pt |
| 界面（Linux） | `Inter` → `Noto Sans CJK SC` | 10pt |
| 聊天正文 / 输入框 | 同族，`content_font()` | 12pt（16px） |
| 资料区昵称 / 设置页标题 | 同族，600 字重 | 11pt / 13pt |

所有平台在 Apple 格局下**开抗锯齿**（`PreferAntialias`），不再用 `NoAntialias` 的宋体点阵。
依据：`typography.md › Ensuring legibility`（macOS 默认 13pt / 最小 10pt）与 `typography.md › Using system fonts`（系统无衬线优先）。
`classic` 格局仍保持宋体 9pt（原版观感），互不干扰。

### 2.4 布局（窄条 205×605，不重排导航）

```
┌───────────────────────────────┐  标题栏 32px  #FBFBFD + 发丝下边线
│ LinX 1.10.17        🗨 👕 │ — ✕│  窗口按钮 6px 圆角 hover 底
├───────────────────────────────┤  资料区 77px  白面 + 发丝下边线
│ ╭──╮ 本机用户        ✔在线 ▾ │  头像：42px 圆形首字母（本）
│ │ 本│ 在忙，急事请直接打电话  │  名字在前、状态靠右（次要灰）
│ ╰──╯ 在线数:0               │
├───────────────────────────────┤  搜索 28px 白胶囊，圆角 9px
│ 🔍 搜索好友…                  │
├───────────────────────────────┤  图标行 40px，当前视图 = 浅蓝胶囊
│  ( 🗨 )   👥▾     🕘     🌐   │
├───────────────────────────────┤  列表：白面，行高 46 / 分组 26
│ ⌄ 我的好友 (2)                │  分组标题：小一号的次要灰
│  ⓚ 张伟(DESKTOP-A1B2)    ❸   │  头像 22px 圆片 + 名字(主文字) + 主机(次要)
│     192.168.1.39              │  第二行 9pt 次要灰
├───────────────────────────────┤  底栏 71px 窗底 + 发丝上边线
│ ╭──╮  📅 📁 📄 🌐 ⊞          │  11 颗单色线稿（次要灰，hover 蓝）
│ │≡ │  ↻ 👥 🔧 📄 🔍 ?        │  左下主菜单：44px 实心蓝圆 + 白图标
│ ╰──╯                          │
└───────────────────────────────┘
```

聊天窗（860×620）的改动集中在"外壳与控件"：浅色平底标题栏（28px 圆形头像）、工具条 34px 圆角悬停、
输入区变成**圆角白色输入卡**（聚焦时 1px 蓝描边）、底部"关闭"是蓝色文字按钮、"发送 ▾"是**实心蓝胶囊**；
右侧文件面板去掉薄荷绿表头，改成无网格线 + 次要灰表头。

### 2.5 签名元素与动效

- **签名**：圆形首字母头像（稳定配色 10 色，白字对比度全部 ≥ 5.0:1）+ 左下实心蓝主菜单圆钮。
  它属于这个产品：通讯录里"谁"是第一信息，头像承担识别，别的都是配角。
- **动效**：无新增动画。Apple 格局只有原生 hover / pressed 状态；原来的托盘闪烁、窗口抖动等行为不动。

---

## 3. 先挑自己的刺（critique before / after）

**如果照抄"AI 味模板"会得到什么？** 米色 + 衬线标题 + 陶土色、或纯黑 + 荧光绿；这里都不是：
令牌取自 Apple 系统语义色（`systemBlue / label / secondaryLabel / separator`），
形状语言是"平色面 + 发丝线 + 8px 圆角 + 胶囊选中"，落在已有的信息架构上。

**一个大胆的点，其余安静**：实心蓝只出现在两处——主菜单圆钮、聊天窗"发送"胶囊；
列表、分组、次要操作全部降为灰阶。符合 `buttons.md › Style`：
“Keep the number of prominent buttons to one or two per view.”

**拿掉一件多余的装饰**：原版标题栏/资料区/图标行/底栏那四层"薄荷绿渐变 + 带间刻痕"整块拿掉，
换成白面与发丝线。信息层级反而更清楚（`layout.md › Visual hierarchy`：按重要性排序内容）。

**平台约定**：窗口按钮仍在右上（Windows/Linux 用户熟悉的位置），没有伪装成 macOS 红绿灯；
键盘快捷键、右键菜单、拖放、双击最大化等行为一律未改。`sidebars.md › Best practices` 说侧栏不超过两级——
设置窗仍是 12 项一级导航，没有加层级。

---

## 4. 实施清单（按代码位置）

| 文件 | 改动 |
| --- | --- |
| `linx/ui/theme.py` | `Palette` 新增 `on_primary` 与 `chrome="apple"`、`is_apple`；新增 `apple_light` / `apple_dark` 两套皮肤（置顶）；`DEFAULT_SKIN="apple_light"`；新增 `_APPLE_QSS`（`string.Template`，令牌全量推导）与 `_build_apple_qss`，`build_qss` 按格局分流；新增 `_font_faces(chrome)` / `set_active_chrome`，`apply_global_font(..., chrome=)`、`content_font` 支持 Apple 字体栈与抗锯齿；状态色改为 Apple 系统色；`on_title_c` 在 Apple 下取正文色 |
| `linx/ui/widgets.py` | `InitialsAvatar` 新增 `monogram` 画法（圆形渐变 + 白色首字，`set_avatar_style` 全局切换）与 `set_size()`；`_MONOGRAM_COLORS` 十色 |
| `linx/ui/peer_tree.py` | Apple 下：树底色改纯平、无左右边线；分组图标改为细线 chevron；分组标题降为次要灰小字；好友行左右缩进 8px / 间距 8px、主机名降为次要色、第二行 9pt；未读徽标加 600 字重 |
| `linx/ui/main_window.py` | 新增 `_apply_chrome_metrics()`：标题栏 32px、顶边 0px、图标行 40px + 22px 图标、搜索胶囊留边、头像圆形化、好友树行高 26/46、主菜单圆钮 24px 反白图标；资料区第一行 Apple 下"名字在前、状态靠右"；`_apply_icon` 支持 `active`（当前视图变蓝）与 meButton 反白；`_set_active_tab` 重刷图标；`apply_theme` 传 `chrome` 并调用上述 |
| `linx/ui/chat_window.py` | `ChatTitleBar.refresh()` 在 Apple 下：头像 28px 垂直居中、标题栏留白 10/8px；换肤时重算 |
| `linx/ui/message_view.py` | `_accent_pair` / `_link_color`：Apple 下收到=标签色、发出=强调蓝、系统/提示=次要灰、链接=强调蓝 |
| `linx/ui/transfer_panel.py` | Apple 下：标题行用 UI 字体半粗；紧凑表格无网格线 + 次要灰表头 + 浅主题选中底；滚动条换 8px 胶囊；小按钮/接收按钮改圆角描边；文件图标取次要色；完成态绿用可读绿（`#1E8E3E`） |
| `linx/ui/settings_dialog.py` | `_NavDelegate` 新增 Apple 分支：去掉渐变蓝球，改成 34px 侧栏行——图标（选中蓝 / 未选灰）+ 胶囊选中底 + 半粗文字；滚动条同步 |
| `linx/ui/multi_chat.py` / `group_chat.py` | 表格水平滚动条在 Apple 下换 8px 细条 |
| `linx/store/config.py` | 默认 `skin="apple_light"`、`version=5`；迁移 v5：只把仍是老默认 `steel` 的配置迁到 `apple_light`（v4: `fluent → steel` 保留；主动挑的其他皮肤不动） |
| `tools/render_settings_preview.py` | 新增设置窗预览脚本（真实 `LinxApp` → `apply_theme()` → `SettingsDialog`） |
| `tests/test_theme_chrome.py`、`tests/test_ui_smoke.py` | 默认皮肤断言更新为 Apple；原版格局的像素/颜色判据改成显式对 `steel` 验证，不随默认值漂移 |

未改动：协议、引擎、所有菜单/快捷键/文案、`classic` 与 `modern` 格局的 QSS 模板（`tests/test_theme_chrome.py` 仍全量守着）。

> **2026-12-19 皮肤菜单精简**：按用户要求，内置皮肤从 16 套精简到 4 套 —— 只保留
> Apple 浅色 / Apple 深色 / 钢蓝 / 陶土。删掉的 12 套（贵族紫、水晶蓝、天际蓝、
> 苹果绿、沙漠黄、玫瑰红、Windows 经典、石墨深色、Fluent 浅色、Material 3 浅紫、
> Catppuccin 深夜紫、Nord 冷蓝）从 `SKINS` 与设置菜单移除；老配置里存着这些 key
> 时 `get_palette()` 自动回退到默认（Apple 浅色），不会崩。`classic` / `modern`
> 两种**格局**的代码路径与皮肤包导入导出能力均未删除，只是不再有对应的内置配色。

---

## 5. 验证

- 视觉对照（Windows 真实字体，`QT_QPA_PLATFORM=windows`）：
  - `_ref/ui_before_main.png` → `_ref/ui_after3_main.png`（浅色主窗）
  - `_ref/ui_before_chat.png` → `_ref/ui_after4_chat.png`（浅色聊天窗）
  - `_ref/ui_after3_settings.png`（设置窗）、`_ref/ui_after3_main_dark.png` / `ui_after4_chat_dark.png` / `ui_after3_settings_dark.png`（深色）
- 设置窗渲染脚本：`tools/render_settings_preview.py --page 6 [--skin apple_dark]`
- 样式表覆盖：Apple QSS 193 条规则 ⊇ 经典 QSS 的 178 条（无遗漏选择器）
- 单测（`QT_QPA_PLATFORM=offscreen`，**未跑全量**，按用户要求只跑相关模块）：
  - `tests.test_theme_chrome`、`tests.test_skin_package`、`tests.test_tooltip_bubble`、
    `tests.test_message_view_links`、`tests.test_multi_chat`、`tests.test_self_chat`、
    `tests.test_chat_input_keys`、`tests.test_transfer_monitor`、`tests.test_transfer`、
    `tests.test_screenshot_tutorial`、`tests.test_self_name`、`tests.test_group_menu_and_members`、
    `tests.test_i18n`：**全部通过**（含更新后的默认皮肤/迁移断言）。
  - `tests.test_ui_smoke.TestUISmoke`：147 条，**141 通过 / 1 跳过 / 4 失败 + 1 错误**；
    这 5 条（`test_port_set_before_start_actually_takes_effect` 的 sqlite 锁、
    `test_dock_*` 3 条、`test_edge_resize_filter_is_reachable_on_child_widgets`）
    在 1.10.17 基线源码（备份 zip 解压）上**同样失败**，是 offscreen 环境的老问题，不是本次改动引入。
  - 钢蓝（classic）皮肤主窗已重渲染与 `_ref/ui_before_main.png` 逐像素一致，原版格局未被带偏。

## 6. 回滚与边界

- 回滚整套：`git checkout backup/1.10.17-pre-apple-ui` 或解压 `_backup/apple_ui_redesign_20261219_114313/linx-1.10.17-src.zip`。
- 只换回旧外观：设置 → 显示设置 → 皮肤 → 「钢蓝」（原版格局）或「Apple 深色」；老配置升级时自动迁到 Apple 浅色。
- 已知边界：
  - `classic` / `modern` 皮肤下的代码路径保持原样，但**新布局度量只在 Apple 格局生效**；
  - 设置窗「界面字号」仍存 9pt，Apple 格局实际按 ≥10pt 渲染（避免 9pt 无衬线中文发虚）；
  - 没有做"跟随系统深浅色自动切换"（Apple 建议提供浅/深两套，这里以两套皮肤并列提供）；
  - 没有对全应用每个弹窗做逐控件无障碍审计（表情面板等少量旧控件仍有历史硬编码灰字）；
  - 多人群发窗 / 群聊窗 / 共享文件窗 / 聊天记录窗已随调色板与全局 QSS 换色（表格选中、按钮、链接都走新令牌），
    但它们那些按原版逐像素画的自绘图标带与紧凑列宽没有重画；
  - 右侧文件面板的表格仍保留原版的紧凑列宽与行高（功能布局未动，只换配色与控件外观）。
