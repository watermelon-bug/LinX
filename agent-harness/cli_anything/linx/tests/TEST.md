# LinX harness 测试计划（TEST.md）

目标：用 CLI 驱动**真实的邻讯进程**，覆盖"只有点鼠标才会出现"的那类缺陷。

## 测试清单

| 文件 | 数量 | 说明 |
|---|---|---|
| `test_core.py` | 6 | RPC 会话文件、无 daemon 时的错误、CLI 帮助/退出码 |
| `test_full_e2e.py` | 6 | 启 daemon（真实 Qt 应用）→ 注入报文 / 开聊天窗 / 读日志 → 停 daemon |

## 单元测试（test_core.py）

`core/rpc.py`
- `write_session` / `read_session` 往返
- 会话文件损坏时 `read_session` 返回 None（不抛）
- 无 daemon 时 `call()` 抛 `RpcError` 且提示可操作
- `clear_session()` 幂等

## E2E（test_full_e2e.py，真实后端）

1. **daemon 生命周期**：`daemon start --headless` → `status --json` 有 version/port → `daemon stop`
2. **注入文本触发开窗**：`message` → `windows --json` 出现该 IP 的聊天窗
3. **0x77 开窗并留日志**：`open-you` → 日志含 `OPEN_YOU(0x77)` 与 `新建聊天窗`（含调用链）
4. **0x72 应答**：`inject -c 0x72` → 日志含 `已回 0x73`
5. **贴顶吸附与热区**：`dock apply --on` → `y == screen_top`、`h == 3`；`dock probe` 只命中面板横向范围
6. **CLI 子进程**：`--help`、`status --json`、未知命令返回非 0

## 需实机（真实光标）的手工验证

`cursor` 命令依赖系统光标，headless 下不可用，因此以下三条在 `--show` 模式下人工/脚本跑：

- 左/右边缘滑过 → 进入内部，`override` 必须回到 `None`
- 顶/底边缘滑过 → 进入内部，同上
- 边缘拖动释放后进入内部，同上

---

# 测试结果

（见文件末尾，运行后追加）
rootdir: D:\WorkBuddy_Projects\WorkBuddy\2026-10-11-20-08-27\LinX
configfile: pyproject.toml
collecting ... collected 12 items

cli_anything\linx\tests\test_core.py::test_session_roundtrip PASSED      [  8%]
cli_anything\linx\tests\test_core.py::test_broken_session_returns_none PASSED [ 16%]
cli_anything\linx\tests\test_core.py::test_call_without_daemon_raises PASSED [ 25%]
cli_anything\linx\tests\test_core.py::test_clear_session_is_idempotent PASSED [ 33%]
cli_anything\linx\tests\test_core.py::test_cli_help_lists_daemon_and_cursor PASSED [ 41%]
cli_anything\linx\tests\test_core.py::test_unknown_command_fails PASSED  [ 50%]
cli_anything\linx\tests\test_full_e2e.py::test_status_reports_real_app PASSED [ 58%]
cli_anything\linx\tests\test_full_e2e.py::test_inject_text_opens_chat_window PASSED [ 66%]
cli_anything\linx\tests\test_full_e2e.py::test_open_you_opens_window_with_caller_chain PASSED [ 75%]
cli_anything\linx\tests\test_full_e2e.py::test_getpubkey_is_answered PASSED [ 83%]
cli_anything\linx\tests\test_full_e2e.py::test_dock_snaps_and_hit_is_limited PASSED [ 91%]
cli_anything\linx\tests\test_full_e2e.py::test_unknown_rpc_command_surfaces_error PASSED [100%]

============================= 12 passed in 6.25s ==============================

## 汇总

- 12 项全部通过（6 单元 + 6 E2E），真实后端，无 mock
- 手工实机（`--show` 模式，真实系统光标）：

| 动作 | 结果 |
|---|---|
| 左边缘 1024,700 | override=SizeHorCursor |
| 进入内部 1200,700 | override=None ✅ 不残留 |
| 顶边 1200,451 | override=SizeVerCursor |
| 回到内部 1200,700 | override=None ✅ |
| 右边缘 1530,700 | override=SizeHorCursor |
| 回到内部 1200,700 | override=None ✅ |
| 贴顶收起 | y=0、h=3（吸附正确） |
| 贴顶展开 | y=0（不再缩进屏幕上方） |
| 热区 (1187,1) | 命中 |
| 热区 (50,1)/(900,1) | 未命中 ✅ |

## 覆盖缺口

- 边缘**拖动释放**后的光标：需要真实按下/拖动，`SetCursorPos` 无法模拟，仍需人工点一次
- macOS / Wayland：无实机
