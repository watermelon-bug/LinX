# -*- coding: utf-8 -*-
"""中英文本地化（§2.232）。

## 为什么"中文原文当 key"

项目里有 3700+ 条界面文案，如果照 Qt 那套给每条编号（``QT_TRANSLATE_NOOP`` +
``.ts`` 文件），改一句文案就要重跑 ``pyside6-lupdate``，而且 diff 里全是数字 ID。
这里直接用**中文原文**做 key：

```python
from linx.i18n import tr

label.setText(tr("发送"))
# en.json: {"发送": "Send"}
```

好处：

* 一眼能看出翻的是哪句；缺 key 就**回退原文**（没翻的地方不会变成空白）；
* 新增文案不用先"注册"，先在 UI 里写中文，翻译表慢慢补；
* 中文模式下 `tr()` 恒等返回原文 —— **默认语言的行为与改造前逐字节一致**，
  1400 条断言不受影响。

## 语言从哪来

1. 环境变量 ``LINX_LANG``（``zh`` / ``en``）—— 测试与 CI 用它固定语言；
2. 配置文件 ``settings.language``（界面里切换，落盘）；
3. 都没有 ⇒ ``zh``。

## 切换语言

:func:`set_language` 只换表不重建界面。界面想立即生效，监听 :func:`on_change`
注册的回调（主窗会重开当前窗口 / 刷新可见文案）。
"""

from __future__ import annotations

import json
import os
from typing import Callable

__all__ = [
    "LANGUAGES",
    "available_languages",
    "current_language",
    "on_change",
    "set_language",
    "tr",
]

#: 支持的语言 → 显示名（下拉框里就用这个）
LANGUAGES: dict[str, str] = {"zh": "中文", "en": "English"}

DEFAULT_LANGUAGE = "zh"
_ENV = "LINX_LANG"

_HERE = os.path.dirname(os.path.abspath(__file__))

_lang: str = DEFAULT_LANGUAGE
#: 当前语言的词典（中文模式下为空表 ⇒ `tr()` 恒等）
_table: dict[str, str] = {}
_listeners: list[Callable[[str], None]] = []


def available_languages() -> list[tuple[str, str]]:
    """``[("zh", "中文"), ("en", "English")]``"""
    return list(LANGUAGES.items())


def current_language() -> str:
    return _lang


def _load_table(code: str) -> dict[str, str]:
    """读 ``linx/i18n/<code>.json``；读不到就当没有（回退原文）。"""
    if code == DEFAULT_LANGUAGE:
        return {}
    path = os.path.join(_HERE, f"{code}.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    # 允许带一个 "_meta" 之类说明键，只要值是字符串就收
    return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}


def set_language(code: str, *, notify: bool = True) -> str:
    """切换语言并（可选）通知界面。返回实际生效的语言。"""
    global _lang, _table
    code = (code or "").strip().lower()
    if code not in LANGUAGES:
        code = DEFAULT_LANGUAGE
    _lang = code
    _table = _load_table(code)
    if notify:
        for fn in list(_listeners):
            try:
                fn(code)
            except Exception:                                 # noqa: BLE001
                # 某个窗口刷新失败不能拖垮整个切换
                import logging

                logging.getLogger("linx.i18n").exception("语言切换回调失败")
    return _lang


def on_change(callback: Callable[[str], None]) -> None:
    """注册"语言变了"的回调（窗口可用它刷新自己的文案）。"""
    if callback not in _listeners:
        _listeners.append(callback)


def tr(text: str) -> str:
    """翻译一条文案：``en`` 下查表，缺 key / 非 ``en`` 一律返回原文。"""
    if not _table or not isinstance(text, str):
        return text
    return _table.get(text, text)


def _bootstrap() -> str:
    """模块导入时按环境变量初始化（配置里的值由 App 启动时再覆盖）。"""
    env = os.environ.get(_ENV, "").strip().lower()
    return set_language(env or DEFAULT_LANGUAGE, notify=False)


_bootstrap()
