# LinX agent harness

把邻讯（LinX，PySide6 桌面 IM）变成 **Agent 可驱动**的 CLI，用来跑"只有点鼠标才会出现"的回归测试。

## 关键设计

- **真实后端**：daemon 里跑的就是 `LinxApp` + `MainWindow` + 真实 `ChatWindow`，没有任何替身
- **真实报文路径**：`inject` 调用 `LinxService._on_datagram()` —— 生产代码解析/分发报文的那一条，不另写模拟
- **真实光标**：`cursor` 用 Win32 `SetCursorPos` 移动系统光标，再读 `QApplication.overrideCursor()`

## 安装

```bash
cd agent-harness
pip install -e .
# 或直接：python -m cli_anything.linx.linx_cli
```

## 用法

```bash
# 启动常驻后端（--show 才有真实窗口与光标；--headless 走 offscreen）
python -m cli_anything.linx.linx_cli daemon start --src /path/to/LinX --show --port 24250

linx-harness status                      # 版本/端口/聊天窗/关键设置
linx-harness peers                       # 已发现对端
linx-harness windows                     # 当前聊天窗
linx-harness chat open 192.0.2.10        # 开聊天窗
linx-harness message --ip 192.0.2.10 --text hi   # 模拟收到文本（0x20）
linx-harness open-you --ip 192.0.2.10    # 模拟对端双击（0x77）
linx-harness inject -c 0x72 --ip 192.0.2.10      # 任意报文，支持十六进制
linx-harness cursor 1200 700             # 移动系统光标并回报 override 形状
linx-harness dock apply --on             # 贴顶收起；--off 展开
linx-harness dock probe 1200 1           # 该坐标是否触发展开
linx-harness log -n 60                   # daemon 的 linx.log 尾部
linx-harness daemon stop
```

`--json` 放在子命令**之前**：`linx-harness --json status`。

无子命令时进入 REPL（统一 `ReplSkin`）。

## 为什么需要它

GUI 缺陷（光标残留、贴顶热区、莫名弹窗）在手点之前不可见，单元测试也测不到。
harness 把"移动真实光标 → 读 override 形状"、"注入报文 → 看窗口与日志调用链"变成
可脚本化的两步，回归就能自动化。

## 限制

- 真实光标需要 `daemon start --show`，headless 下 `cursor` 直接报错
- 拖动类交互（按下-移动-释放）无法用 `SetCursorPos` 模拟，仍需人工
- 被测程序必须能被本机 Python 导入（`--src` 指向源码根）
