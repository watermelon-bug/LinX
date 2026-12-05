"""持久化层。

  * :mod:`config` —— 配置（JSON），工作目录定位，原子写入
  * :mod:`history` —— 聊天记录 / 联系人 / 离线队列（SQLite + WAL）

飞秋把配置塞进注册表、数据塞进程序目录；本复刻默认也把**数据和配置都放在
可执行文件所在的目录**（绿色版，§2.77），目录不可写时才回落到各平台的
用户目录（Windows 用 ``%APPDATA%`` / ``%LOCALAPPDATA%``）。
"""

from .config import (
    APP_NAME,
    HOME_ENV,
    Settings,
    SettingsManager,
    app_dir,
    config_dir,
    data_dir,
)
from .history import History, export_messages_to_text

__all__ = [
    "APP_NAME",
    "HOME_ENV",
    "Settings",
    "SettingsManager",
    "app_dir",
    "config_dir",
    "data_dir",
    "History",
    "export_messages_to_text",
]
