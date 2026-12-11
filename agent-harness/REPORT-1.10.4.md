# LinX 1.10.4 验证报告

- 被测软件：邻讯 LinX（PySide6 桌面 IM）
- 源码：`D:\WorkBuddy_Projects\WorkBuddy\2026-10-11-20-08-27\LinX`
- 版本：1.10.4
- 被测产物：`dist_v266\LinX\LinX.exe`
- 测试工具：`agent-harness`（`cli-anything-linx`，真实后端 daemon）
- 时间：2026-12-11 21:20–21:42

## 一、自动化回归（harness）

命令：

```bash
python -m pytest cli_anything/linx/tests -q
```

结果：**16 passed in 11.71s**（6 单元 + 10 E2E，真后端、无 mock）

覆盖：RPC 会话、CLI 形状、真实应用启动、消息开窗、0x77 两种语义、0x72 应答、
贴顶吸附与热区、通知抑制、双击托盘两路行为。

## 二、真实窗口实测（`daemon start --show`，真实系统光标）

### 2.1 边缘光标（用户报"双箭头残留"）

| 位置 | override 形状 |
|---|---|
| (1024,696) 左边缘 | SizeHorCursor |
| (1279,696) 进入内部 | **None** |
| (1279,450) 顶边 | SizeVerCursor |
| (1279,696) 回到内部 | **None** |

结论：进入内部后覆盖光标立即撤销，无残留。

### 2.2 贴顶收起 / 展开 / 热区

| 项 | 结果 |
|---|---|
| 收起 | docked=True，y=0，h=3，**WS_EX_TOOLWINDOW=已设**（不占任务栏） |
| 展开 | docked=False，y=0，h=605，TOOLWINDOW=已清（回到任务栏） |
| 热区 (面板内 x, 1) | 命中 |
| 热区 (面板右侧 +200, 1) | 未命中 |
| 热区 (面板内 x, 300) | 未命中 |

### 2.3 系统通知与闪烁

| 场景 | 结果 |
|---|---|
| 无聊天窗收到消息 | 通知 1 条（Probe） |
| 聊天窗在后台收到消息 | 通知 **0** 条；`闪烁会话=['192.0.2.30']`、`托盘闪烁=True` |
| 双击托盘（有闪烁） | 提醒清空，活动窗口 = `Probe(PROBE-PC)`（即聊天窗） |
| 双击托盘（主窗贴顶收起） | 主窗 docked=False、h=605；2.5s 内不会被自动收起 |

## 三、未覆盖 / 遗留风险

1. **虚机互通未复跑**：虚机 `172.30.128.89` 当前 ping 不通（已关机），且本机账号
   不在 `Hyper-V Administrators`、无 PowerShell Direct 凭据 ⇒ 无法驱动虚机内飞秋。
   真机 0x77 行为结论来自 20:56 那轮抓包（旧代码复现了"凭空建窗"），1.10.4 的
   "不新建"仅由 harness 真实报文验证。
2. **拖动释放后的光标**：`SetCursorPos` 无法模拟"按下-拖动-释放"，仍需人工点一次。
3. **托盘图标闪烁的视觉确认**：自动化只能读到 `tray.is_blinking=True`，看不到实际
   红点交替，需肉眼确认。
4. **macOS / Wayland**：无实机，仅代码路径审查。
5. **headless 差异**：offscreen 下没有系统托盘、`winId` 为假句柄，任务栏/托盘相关
   断言只在 `--show` 模式有效（测试里已按模式区分）。

## 四、复跑方式

```bash
cd agent-harness
python -m cli_anything.linx.linx_cli daemon start --src <LinX 源码根> --show --port 24260
python -m pytest cli_anything/linx/tests -q        # 自动化 16 条
```
