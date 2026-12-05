"""全局热键（截图热键用，Windows ``RegisterHotKey`` + Qt 原生事件过滤）。

教程（官网截图页）方式二："启用截图快捷键，用快捷键开始截图 ——
设置好截图热键后，以后只要按设置的热键即可开始截图"。

飞秋的截图热键是**全局**的：飞秋缩在托盘里也照样能按。Windows 上用
``RegisterHotKey(hwnd=NULL)`` 注册到**线程消息队列**，WM_HOTKEY 由 Qt
事件分发器带出来，:class:`_NativeFilter` 在原生事件过滤层截获并转成
Qt 信号 —— 不需要真正的窗口句柄，也不需要在 WndProc 里玩消息转发。

非 Windows 平台：:class:`GlobalHotkeys` 直接退化成"什么也不做"
（注册返回 ``False``），调用方按未启用处理 —— **不能抛异常**。
"""

from __future__ import annotations

import ctypes
from typing import Optional

from PySide6.QtCore import QObject, Signal

try:  # pragma: no cover - 平台分支
    _USER32 = ctypes.WinDLL("user32", use_last_error=True)  # type: ignore[attr-defined]
    _WM_HOTKEY = 0x0312
    _MOD_ALT = 0x0001
    _MOD_CONTROL = 0x0002
    _MOD_SHIFT = 0x0004
    _MOD_WIN = 0x0008
except AttributeError:  # 非 Windows：ctypes 没有 WinDLL
    _USER32 = None
    _WM_HOTKEY = 0
    _MOD_ALT = _MOD_CONTROL = _MOD_SHIFT = _MOD_WIN = 0

#: 修饰键名 → RegisterHotKey 修饰位
_KEY_MODS = {
    "ctrl": _MOD_CONTROL,
    "control": _MOD_CONTROL,
    "alt": _MOD_ALT,
    "shift": _MOD_SHIFT,
    "win": _MOD_WIN,
    "meta": _MOD_WIN,
}


def supported() -> bool:
    """当前平台支不支持**全局热键**。

    只有 Windows 有 ``RegisterHotKey``。Linux（X11 要 ``XGrabKey``、
    Wayland 干脆不给应用抢全局键）和 macOS（要 Accessibility 授权 +
    ``CGEventTap``）都没有实现，这里统一返回 ``False``。

    ★ 调用方必须把"平台不支持"和"组合被占用"**分开提示** —— 否则用户在
    Linux 上会看到"可能被其他程序占用，修改？"，改十次也没用。
    """
    return _USER32 is not None


def parse_accel(text: str) -> Optional[tuple[int, int]]:
    """把 ``"Ctrl+Alt+A"`` 解析成 ``(修饰位, 虚拟键码)``；解析失败返回 ``None``。

    支持的写法：修饰键 Ctrl/Control/Alt/Shift/Win/Meta（不区分大小写）+
    主键 ``A-Z`` / ``0-9`` / ``F1..F24``。主键必须只有一个。
    """
    if _USER32 is None:
        return None
    raw = text.split("+")
    if any(not segment.strip() for segment in raw):  # "++A" / "Ctrl+" 之类直接拒绝
        return None
    parts = [p.strip().lower() for p in raw]
    if not parts:
        return None
    mods = 0
    for part in parts[:-1]:
        flag = _KEY_MODS.get(part)
        if flag is None:
            return None
        mods |= flag
    key = parts[-1].upper()
    if len(key) == 1 and "A" <= key <= "Z":
        vk = ord(key)
    elif len(key) == 1 and "0" <= key <= "9":
        vk = ord(key)
    elif len(key) in (2, 3) and key.startswith("F") and key[1:].isdigit():
        number = int(key[1:])
        if not 1 <= number <= 24:
            return None
        vk = 0x70 + number - 1  # VK_F1 = 0x70
    else:
        return None
    return mods, vk


class _NativeFilter:
    """把线程队列里的 ``WM_HOTKEY`` 转成 Qt 信号的原生事件过滤器。"""

    def __init__(self, owner: "GlobalHotkeys") -> None:
        self._owner = owner

    def nativeEventFilter(self, event_type, message):  # noqa: N802
        """PySide 原生事件过滤：只认 ``windows_generic_MSG`` 的 WM_HOTKEY。"""
        if _USER32 is not None and event_type == b"windows_generic_MSG":
            import ctypes.wintypes

            try:
                msg = ctypes.wintypes.MSG.from_address(int(message))
            except Exception:  # noqa: BLE001 - 消息结构拿不到就放行
                return False, 0
            if msg.message == _WM_HOTKEY:
                name = self._owner._names.get(int(msg.wParam))
                if name is not None:
                    self._owner.triggered.emit(name)
                    return True, 0
        return False, 0


class GlobalHotkeys(QObject):
    """全局热键登记处。

    用法::

        hotkeys = GlobalHotkeys()
        hotkeys.triggered.connect(lambda name: ...)
        hotkeys.register("screenshot", "Ctrl+Alt+A")   # True/False
        hotkeys.unregister_all()

    同名热键重复注册会先注销旧的；注册失败（组合被别的程序占用 /
    没有修饰键等）返回 ``False``，调用方自己决定怎么提示。
    """

    triggered = Signal(str)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._names: dict[int, str] = {}
        self._next_id = 1
        self._filter = None
        if _USER32 is not None:
            from PySide6.QtCore import QAbstractNativeEventFilter

            wrapper = _NativeFilter(self)

            # PySide 要求过滤器本身是 QAbstractNativeEventFilter 子类；
            # 用一个小代理把调用转发过去。
            class _Proxy(QAbstractNativeEventFilter):
                def nativeEventFilter(self, event_type, message):  # noqa: N802
                    return wrapper.nativeEventFilter(event_type, message)

            self._filter = _Proxy()
            from PySide6.QtCore import QAbstractEventDispatcher

            QAbstractEventDispatcher.instance().installNativeEventFilter(self._filter)

    # ------------------------------------------------------------------

    def register(self, name: str, accel: str) -> bool:
        """注册（或更新）一个全局热键。成功返回 ``True``。"""
        if _USER32 is None:
            return False
        parsed = parse_accel(accel)
        if parsed is None:
            return False
        mods, vk = parsed
        self.unregister(name)
        hotkey_id = self._next_id
        self._next_id += 1
        # hwnd=NULL：WM_HOTKEY 投递到**线程消息队列**，由原生事件过滤器接
        if not _USER32.RegisterHotKey(None, hotkey_id, mods, vk):
            return False
        self._names[hotkey_id] = name
        return True

    def unregister(self, name: str) -> None:
        """注销指定名字的热键（没有就什么都不做）。"""
        if _USER32 is None:
            return
        for hotkey_id, known in list(self._names.items()):
            if known == name:
                _USER32.UnregisterHotKey(None, hotkey_id)
                del self._names[hotkey_id]

    def unregister_all(self) -> None:
        """程序退出 / 换热键前全清。"""
        if _USER32 is None:
            return
        for hotkey_id in list(self._names):
            _USER32.UnregisterHotKey(None, hotkey_id)
        self._names.clear()

    def active_names(self) -> list[str]:
        return list(self._names.values())
