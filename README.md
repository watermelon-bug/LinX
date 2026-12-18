# 邻讯 · LinX

[English](README.en.md) · **中文**

一个 **局域网即时通讯客户端**，纯 Python + PySide6 实现，**协议兼容 IPMSG / 飞鸽 / 飞秋** ——
可以和同一个局域网里正在用这类客户端的同事**直接互发消息、传文件、建群**（**兼容飞秋群聊与群文件共享**），不需要服务器。

> 本项目由 **AI 独立实现**：没有使用、也不包含任何第三方客户端的源码、二进制、图标或素材。
> 协议部分依据公开发布的 IPMSG 规范与互操作性测试完成。

---

## 功能

- **消息**：单聊文本、表情、内嵌图片、截图、窗口抖动
- **表情**：兼容同类客户端的 96 个报文码，本机显示用 Unicode emoji（不分发第三方位图素材）
- **文件**：收发文件 / 文件夹（断点续传、速度限制、自动接收策略）
- **群聊**：建群、邀请成员、群消息、群文件共享、退群 —— **兼容飞秋群聊与飞秋群文件共享**
- **共享**：把自己的目录共享给同网段的人浏览、下载
- **好友**：自动发现（广播/组播）；跨网段好友 IP 设置（IP 范围 / 指定 IP 列表，可分批复刷新）、分组、备注、个性签名、离开状态
- **界面**：多套皮肤、字体、托盘常驻、贴顶自动收起、全局截图热键
- **跨平台**：Windows 10/11、Linux（x86-64 / ARM64）

## 下载

发布页的 Release 里有三个产物：

| 平台 | 文件 | 说明 |
|---|---|---|
| Windows | `LinX.exe`（目录版，需连 `_internal/` 一起解压） | 解压即用，绿色版 |
| Linux x86-64 | `LinX-linux.tar.gz` | 解压后 `./LinX`，需要 glibc ≥ 2.39（Ubuntu 24.04 及以上） |
| Linux ARM64 | `LinX-linux-arm64.tar.gz` | aarch64，要求同上；由 CI 在 arm64 runner 上构建 |

数据（聊天记录、配置、日志、接收到的文件）默认写在**程序所在目录**，整个文件夹可以拷走。

## 从源码运行

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt      # Windows: .venv\Scripts\pip
python main.py
```

要求 Python **3.12+**。国内安装依赖建议加镜像：
`-i https://pypi.tuna.tsinghua.edu.cn/simple`

## 打包

```bash
python packaging/build.py --out dist --windowed     # 目录版
python packaging/build.py --onefile                 # 单文件版（冷启动慢，不推荐）

# ARM64 包必须在 aarch64 机器上打（PyInstaller 不支持交叉编译）。
# 打 v* tag 时 CI 会自动构建并挂到对应 Release；也可手动触发 ci.yml 并填 release_tag。
```

新包只写入一份默认中文的 `settings.json`，**不会**把上一版的数据带进新产物；
聊天记录、群和设置请自行备份 / 还原。

## 测试

全部用标准库 `unittest`，约 1400 条：

```bash
python -m unittest tests.test_protocol tests.test_groups_share tests.test_engine
```

> 有 14 个模块需要**本地抓包样本**（`_ref/`）才能跑，仓库不包含这些样本
> （里面是真实网络报文）。缺少时这些模块会自动 skip，不影响其余用例。
> 见 [docs/samples.md](docs/samples.md)。
>
> 协议细节见 [docs/protocol-notes.md](docs/protocol-notes.md)。

## 网络说明

- 默认监听 **UDP 2425**（和同类客户端一致），文件传输走 TCP 2425
- 首次运行如果杀软/防火墙弹窗，请允许**专用网络**访问，否则只能自己发自己
- 多网卡机器（Hyper-V / WSL / 虚拟网卡多）建议在「设置 → 网络设置 → 指定网卡地址」
  里钉一块网卡，避免消息从错误的网卡发出

## 许可证

- 本项目代码：**MIT**，见 [LICENSE](LICENSE)
- 依赖 PySide6 / Qt：**LGPLv3**。自行发布二进制时，请按 LGPL 要求附带许可文本、
  提供对应 Qt 库的源码获取方式；`_internal/PySide6/Qt/lib` 下的动态库可替换。
