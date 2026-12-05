"""屏幕截图与简单标注。

对应飞秋的"截图"与"编辑图片"。原版的截图是「确定区域 → 编辑 → 完成」；
复写版在此基础上把编辑能力做成了**标注**（画笔 / 颜色 / 笔宽 / 撤销），
因为实际使用中"截完要圈一下重点"是高频需求。

交互**照抄原版**（官网 id7 有"截图增加**自动识别窗口**的功能，增加
**Shift 键微调大小**，增加**编辑图片**功能"，对应教程页
`blog.sina.com.cn/s/blog_c0bac9630101ap1u.html`；遮罩里的四句提示语
也是原版 `feiq.exe` 里的原文，见 `feiq_intel/strings_utf16.txt`
第 18351 / 18907 / 21765 / 31463 行）：

* **自动识别窗口** —— 光标压在哪个窗口上，那个窗口整块高亮，
  **单击一下**即选定（原版教程："新版飞秋会自动识别窗口，对于当前显示
  高亮的窗口，只要在窗口区域内点击下即可"）；
* **拖动** —— 自由框选任意矩形（"按下鼠标左键不放选择截取范围"/
  "松开鼠标左键确定截取范围"）；
* **鼠标左键** —— 在选区内部拖动 = 移动，在选区边上拖动 = 改大小；
* **方向键 / Shift+方向键** —— 微调选区的位置 / 大小（原版提示原文：
  "用鼠标左键或 shift 加方向键调整截取范围的大小和位置"，
  官网那句"Shift 键微调大小"说的就是这个）；
* **双击选区内** —— 完成（"截取范围内双击鼠标左键保存图像，结束操作"）；
* **Esc / 鼠标右键** —— 取消（"按ESC键或鼠标右键退出"）。

多显示器说明：按下截图时以**鼠标所在的那块屏幕**为抓取目标，
否则在双屏环境下会把另一块屏的内容也抓进来，尺寸对不上还很难用。
"""

from __future__ import annotations

import ctypes
import logging
import os
import tempfile
import time
from typing import Optional

from PySide6.QtCore import QEvent, QEventLoop, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QCursor,
    QGuiApplication,
    QImage,
    QKeyEvent,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)
from ..i18n import tr

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 「自动识别窗口」的窗口探测
# ---------------------------------------------------------------------------
# 只在 Windows 上有实现；其它平台 ``_USER32 is None``，函数直接返回 None，
# 遮罩照常支持自由框选 —— 只是少了"光标底下的窗口自动高亮"，**不能抛异常**：
# 这条路径每次鼠标移动都会走。

try:  # pragma: no cover - 平台分支
    _USER32: Optional[ctypes.CDLL] = ctypes.WinDLL("user32", use_last_error=True)  # type: ignore[attr-defined]
except AttributeError:  # 非 Windows：ctypes 没有 WinDLL
    _USER32 = None


class _Rect(ctypes.Structure):  # pragma: no cover - 平台分支
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


#: 桌面 / 任务栏之类的"窗口"（原版也不会把它们框出来）。
_SKIP_CLASSES = frozenset(
    {
        "Progman",
        "WorkerW",
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
        "Windows.UI.Core.CoreWindow",
    }
)


def _bind_user32() -> None:  # pragma: no cover - 平台分支
    """声明这几个 API 的参数类型。

    **必须声明** —— 不声明时 ctypes 按 ``c_int`` 传参，64 位下 HWND 这类
    句柄会被截断，拿到的是别的窗口甚至直接崩。
    """
    if _USER32 is None:
        return
    _USER32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_Rect)]
    _USER32.GetWindowRect.restype = ctypes.c_bool
    _USER32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    _USER32.IsWindowVisible.restype = ctypes.c_bool
    _USER32.IsIconic.argtypes = [ctypes.c_void_p]
    _USER32.IsIconic.restype = ctypes.c_bool
    _USER32.GetWindowThreadProcessId.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    _USER32.GetWindowThreadProcessId.restype = ctypes.c_ulong
    _USER32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    _USER32.GetClassNameW.restype = ctypes.c_int


_bind_user32()


def _class_name(hwnd: int) -> str:  # pragma: no cover - 平台分支
    if _USER32 is None:
        return ""
    buffer = ctypes.create_unicode_buffer(256)
    try:
        _USER32.GetClassNameW(hwnd, buffer, 256)
    except Exception:  # noqa: BLE001 - 探测失败等于"没识别到"，不该让截图崩
        return ""
    return buffer.value


def desktop_window_rect(
    point: QPoint, dpr: float = 1.0, skip_pid: Optional[int] = None
) -> Optional[QRect]:
    """取 ``point``（Qt 全局**逻辑**坐标）处最上层可见顶层窗口的矩形。

    返回的矩形同样是全局逻辑坐标；非 Windows、该点落在桌面/任务栏上、
    或探测本身出错时返回 ``None``（调用方就当"没识别到窗口"）。

    用 ``EnumWindows`` 是因为它**按 z 序从上到下**枚举，第一个命中的就是
    用户视觉上看到的那个窗口；而 ``WindowFromPoint`` 会命中我们自己的
    全屏遮罩（它在最上面），拿到的是遮罩自己 —— 所以不用它。

    ⚠️ 逻辑↔物理坐标换算用"整体除以 dpr"，在**逐显示器缩放不一致**的
    多屏环境下会有偏差（原版项目面向单屏 100% 缩放，够用）。
    """
    if _USER32 is None:
        return None
    try:
        scale = float(dpr) or 1.0
        px = int(point.x() * scale)
        py = int(point.y() * scale)
    except (AttributeError, TypeError, ValueError):
        return None

    handles: list[int] = []

    try:

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_ssize_t)  # type: ignore[attr-defined]
        def _collect(hwnd, _lparam):  # pragma: no cover - 回调
            handles.append(hwnd or 0)
            return True

        if not _USER32.EnumWindows(_collect, 0):
            return None
    except Exception:  # noqa: BLE001
        return None

    rect = _Rect()
    for hwnd in handles:
        if not hwnd:
            continue
        try:
            if not _USER32.IsWindowVisible(hwnd) or _USER32.IsIconic(hwnd):
                continue
            pid = ctypes.c_ulong(0)
            _USER32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if skip_pid is not None and pid.value == skip_pid:
                continue
            if _class_name(hwnd) in _SKIP_CLASSES:
                continue
            if not _USER32.GetWindowRect(hwnd, ctypes.byref(rect)):
                continue
        except Exception:  # noqa: BLE001
            continue
        if rect.left <= px < rect.right and rect.top <= py < rect.bottom:
            return QRect(
                int(rect.left / scale),
                int(rect.top / scale),
                max(1, int((rect.right - rect.left) / scale)),
                max(1, int((rect.bottom - rect.top) / scale)),
            )
    return None


class ScreenshotOverlay(QWidget):
    """全屏遮罩，用于确定截图区域。

    交互见模块 docstring（照抄原版教程四步：开始截图 → 确定区域 →
    编辑图片 → 确定完成）。内部是一个小状态机：

    * ``_region`` 已确定的选区（``None`` = 还没确定）；
    * ``_auto``   光标底下的窗口矩形（未确定选区时才跟踪）；
    * ``_mode``   本次左键按住要干什么：``"select"`` 拉新框 /
      ``"move"`` 挪选区 / ``"resize"`` 改大小 / ``None`` 空转。

    选区确定后**下方浮出一排工具条**（教程："点击截图区域下方的
    编辑图片按钮"）—— 编辑图片 / 保存 / 取消 / 确定完成；
    放不下时浮到选区上方。
    """

    captured = Signal(QImage)
    cancelled = Signal()
    #: 点了「编辑图片」——带上当前选区图像，直接进编辑器
    editRequested = Signal(QImage)
    #: 点了「保存」并成功落盘 —— 参数是文件路径
    saved = Signal(str)

    #: 判定"这是拖动而不是单击"的位移阈值（px）
    DRAG_SLOP = 4
    #: 鼠标离选区边界多少像素内算"抓住边"（改大小）
    HANDLE = 5
    #: 拖出来的框小于这个尺寸就当成误触，丢掉
    MIN_SIZE = 4
    #: 选区下方工具条离选区底边的间距（px）
    BAR_GAP = 8

    #: 选区工具条： ``(文案, 动作)`` —— 文案里的两个动作名出自教程
    #: （"点击截图区域下方的编辑图片按钮" / "可按确定完成按钮"），
    #: 保存/取消是原版同排的另外两颗。
    BAR_ACTIONS = (tr("编辑图片"), tr("保存"), tr("取消"), tr("确定完成"))

    _HANDLE_CURSORS = {
        "n": Qt.SizeVerCursor,
        "s": Qt.SizeVerCursor,
        "w": Qt.SizeHorCursor,
        "e": Qt.SizeHorCursor,
        "nw": Qt.SizeFDiagCursor,
        "se": Qt.SizeFDiagCursor,
        "ne": Qt.SizeBDiagCursor,
        "sw": Qt.SizeBDiagCursor,
        "in": Qt.SizeAllCursor,
    }

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(None)
        # ★ 1.9.13（§2.153）：这里用**普通顶层窗口**，不再用 ``Qt.Tool``。
        #   起因是"藏掉调用方窗口后，遮罩是不是就露不出来了"的怀疑 —— 但
        #   ``tools/_probe_overlay_exposure.py`` 在真平台上把「应用里最后一个
        #   可见窗口藏掉」这个条件做出来对比，两种 flag 都是
        #   ``isVisible=True / isExposed=True`` ⇒ **不是根因**，别把它当结论。
        #   换成 ``Qt.Window`` 的唯一理由是"顶层窗口不随应用失活被平台连坐"，
        #   代价是截图期间会出现在任务栏/Alt+Tab（截完即关）。
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Window)
        self.setCursor(Qt.CrossCursor)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        # 不开鼠标跟踪的话不按键就没有 move 事件 ⇒ 自动识别窗口永远不会亮
        self.setMouseTracking(True)

        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        assert screen is not None
        self._screen = screen
        self._origin = screen.geometry().topLeft()
        self._full: QPixmap = screen.grabWindow(0)
        self._dpr = self._full.devicePixelRatio() or 1.0
        if self._full.isNull():
            # 抓屏失败也要留痕：否则界面表现为"遮罩一片黑，选完也没图"
            log.error("抓屏返回空图（screen=%s geometry=%s）", screen.name(), screen.geometry())

        self.setGeometry(screen.geometry())

        self._region: Optional[QRect] = None
        self._auto: Optional[QRect] = None
        self._mode: Optional[str] = None
        self._edges = ""
        self._press = QPoint()
        self._moved = False
        self._anchor = QRect()
        self._grab = QPoint()
        #: 选区工具条：悬停 / 按下的按钮序号（-1 = 无）
        self._bar_hover = -1
        self._bar_pressed = -1

    # -- 选区状态 -------------------------------------------------------

    def region(self) -> Optional[QRect]:
        """当前已确定的选区（窗口坐标），未确定时 ``None``。"""
        return QRect(self._region) if self._region is not None else None

    def set_region(self, rect: Optional[QRect]) -> None:
        """设置选区并夹进窗口范围（``None`` = 清空）。"""
        if rect is None or rect.isNull():
            changed = self._region is not None
            self._region = None
            self._mode = None
            self._edges = ""
            if changed:
                self.update()
            return
        clamped = self._clamp(rect.normalized())
        if clamped != self._region:
            self._region = clamped
            self.update()

    def auto_rect(self) -> Optional[QRect]:
        """"自动识别窗口"当前高亮到的窗口矩形（没有则 ``None``）。"""
        return QRect(self._auto) if self._auto is not None else None

    def _clamp(self, rect: QRect) -> QRect:
        """把矩形夹进窗口内，并保证至少 ``1×1``。"""
        bounds = self.rect()
        result = QRect(rect)
        result.setWidth(max(1, min(result.width(), bounds.width())))
        result.setHeight(max(1, min(result.height(), bounds.height())))
        if result.left() < 0:
            result.moveLeft(0)
        if result.top() < 0:
            result.moveTop(0)
        if result.right() > bounds.right():
            result.moveRight(bounds.right())
        if result.bottom() > bounds.bottom():
            result.moveBottom(bounds.bottom())
        return result

    def nudge(self, dx: int, dy: int) -> bool:
        """方向键：整体挪动选区。返回是否真的动了。"""
        if self._region is None:
            return False
        self.set_region(self._region.translated(dx, dy))
        return True

    def grow(self, dw: int, dh: int) -> bool:
        """Shift+方向键：只动**右下角**、左上角钉住。

        官网那句"Shift 键微调大小"就是它，所以方向键组合刻意**只改尺寸**、
        不改位置 —— 否则"微调"和"移动"会分不清。
        """
        if self._region is None:
            return False
        rect = QRect(self._region)
        rect.setWidth(max(1, rect.width() + dw))
        rect.setHeight(max(1, rect.height() + dh))
        self.set_region(rect)
        return True

    def confirm(self) -> None:
        """用当前选区完成截图；没有选区就用整屏。"""
        region = self._region if self._region is not None else self.rect()
        if region.width() < 1 or region.height() < 1:
            return
        self._finish(self._full.copy(self._to_image_rect(region)).toImage())

    # -- 选区下方的工具条（教程"三、编辑截图"：编辑图片按钮在选区下方） --

    def _bar_layout(self) -> tuple[Optional[QRect], list[QRect]]:
        """工具条整体矩形与每颗按钮的矩形；没有选区时整体为 ``None``。

        默认浮在选区**下方** ``BAR_GAP`` 处；贴着屏幕底放不下时翻到
        选区**上方**。水平方向以选区中心对齐并夹进屏幕。
        """
        if self._region is None:
            return None, []
        metrics = self.fontMetrics()
        buttons = list(self.BAR_ACTIONS)
        btn_w = max(metrics.horizontalAdvance(t) + 16 for t in buttons)
        btn_h = metrics.height() + 6
        gap = 6
        bar_w = gap * (len(buttons) + 1) + btn_w * len(buttons)
        bar_h = btn_h + 10
        x = self._region.center().x() - bar_w // 2
        x = max(2, min(x, self.width() - bar_w - 2))
        y = self._region.bottom() + 1 + self.BAR_GAP
        if y + bar_h > self.height() - 2:
            y = self._region.top() - self.BAR_GAP - bar_h
        y = max(2, y)
        bar = QRect(x, y, bar_w, bar_h)
        rects = [
            QRect(x + gap + i * (btn_w + gap), y + 5, btn_w, btn_h)
            for i in range(len(buttons))
        ]
        return bar, rects

    def _bar_button_at(self, point: QPoint) -> int:
        """``point`` 压在工具条的第几颗按钮上；没有则 ``-1``。"""
        _, rects = self._bar_layout()
        for index, rect in enumerate(rects):
            if rect.contains(point):
                return index
        return -1

    def _run_bar_action(self, index: int) -> None:
        """执行工具条按钮（文案与教程四步一一对应）。"""
        action = self.BAR_ACTIONS[index] if 0 <= index < len(self.BAR_ACTIONS) else ""
        if action == "编辑图片":
            region = self._region if self._region is not None else self.rect()
            image = self._full.copy(self._to_image_rect(region)).toImage()
            self.hide()
            self.editRequested.emit(image)
            self.close()
        elif action == "保存":
            self._save_to_file()
        elif action == "取消":
            self.close()
            self.cancelled.emit()
        elif action == "确定完成":
            self.confirm()

    def _save_to_file(self) -> None:
        """「保存」：弹另存为，把选区图像落盘；成功后结束截图。"""
        region = self._region if self._region is not None else self.rect()
        image = self._full.copy(self._to_image_rect(region)).toImage()
        default = tr('截图-{0}.png').format(time.strftime('%Y%m%d-%H%M%S'))
        target, _ = QFileDialog.getSaveFileName(
            self, tr("保存截图"), default, "PNG 图片 (*.png)"
        )
        if not target:
            return
        if image.save(target, "PNG"):
            self.hide()
            self.saved.emit(target)
            self.close()
        else:
            QMessageBox.warning(self, tr("保存失败"), tr("无法写入文件，请换个位置试试。"))

    # -- 绘制 -----------------------------------------------------------

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        try:
            # 先把抓到的画面铺满，再压一层半透明黑，做出"选区外变暗"的效果
            painter.drawPixmap(self.rect(), self._full)
            painter.fillRect(self.rect(), QColor(0, 0, 0, 110))

            region = self._region or self._auto
            if region is not None:
                self._paint_region(painter, region, active=self._region is not None)
            if self._region is not None:
                self._paint_bar(painter)
            self._paint_hints(painter)
        finally:
            painter.end()

    def _paint_region(self, painter: QPainter, region: QRect, active: bool) -> None:
        painter.drawPixmap(region, self._full, self._to_image_rect(region))
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor("#1e88e5"), 2 if active else 1))
        painter.drawRect(region)
        if active:
            # 四角 + 四边中点各一个小方块，提示"这里可以拖"
            painter.setBrush(QColor("#1e88e5"))
            painter.setPen(Qt.NoPen)
            for point in self._handle_points(region):
                painter.drawRect(QRect(point.x() - 2, point.y() - 2, 5, 5))
        painter.setPen(QColor("#ffffff"))
        painter.drawText(
            region.adjusted(4, 4, -4, -4),
            Qt.AlignLeft | Qt.AlignTop,
            f"{region.width()} × {region.height()}",
        )

    @staticmethod
    def _handle_points(region: QRect) -> list[QPoint]:
        left, right = region.left(), region.right()
        top, bottom = region.top(), region.bottom()
        mid_x = (left + right) // 2
        mid_y = (top + bottom) // 2
        return [
            QPoint(left, top),
            QPoint(mid_x, top),
            QPoint(right, top),
            QPoint(left, mid_y),
            QPoint(right, mid_y),
            QPoint(left, bottom),
            QPoint(mid_x, bottom),
            QPoint(right, bottom),
        ]

    def _paint_bar(self, painter: QPainter) -> None:
        """选区下方的工具条：白底圆角条 + 四颗按钮（悬停/按下有底色）。"""
        bar, rects = self._bar_layout()
        if bar is None:
            return
        painter.setPen(QPen(QColor("#1e88e5"), 1))
        painter.setBrush(QColor(255, 255, 255, 240))
        painter.drawRoundedRect(bar, 4, 4)
        for index, (text, rect) in enumerate(zip(self.BAR_ACTIONS, rects)):
            if index == self._bar_pressed:
                painter.setBrush(QColor("#1e88e5"))
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(rect, 3, 3)
                painter.setPen(QColor("#ffffff"))
            elif index == self._bar_hover:
                painter.setBrush(QColor("#e3f2fd"))
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(rect, 3, 3)
                painter.setPen(QColor("#1e88e5"))
            else:
                painter.setPen(QColor("#333333"))
            painter.drawText(rect, Qt.AlignCenter, text)

    def _paint_hints(self, painter: QPainter) -> None:
        """提示语 —— 四句都来自原版 ``feiq.exe`` 的字符串表。"""
        if self._mode == "select":
            lines = ["按下鼠标左键不放选择截取范围"]
        elif self._region is not None:
            lines = [
                "用鼠标左键或 shift 加方向键调整截取范围的大小和位置",
                "截取范围内双击鼠标左键保存图像，结束操作",
                "按ESC键或鼠标右键退出",
            ]
        else:
            lines = ["鼠标移到窗口上单击即可选中该窗口 · 或按住左键拖动框选"]

        metrics = painter.fontMetrics()
        width = max(metrics.horizontalAdvance(line) for line in lines) + 24
        height = metrics.height() * len(lines) + 16
        box = QRect(0, 0, width, height)
        box.moveCenter(QPoint(self.width() // 2, 60))
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(0, 0, 0, 150))
        painter.drawRoundedRect(box, 6, 6)
        painter.setPen(QColor("#ffffff"))
        for index, line in enumerate(lines):
            painter.drawText(
                QRect(
                    box.x() + 12,
                    box.y() + 8 + index * metrics.height(),
                    box.width() - 24,
                    metrics.height(),
                ),
                Qt.AlignLeft | Qt.AlignVCenter,
                line,
            )

    def _to_image_rect(self, region: QRect) -> QRect:
        """把窗口坐标换算成抓图的物理像素坐标（考虑 DPI 缩放）。"""
        dpr = self._dpr
        return QRect(
            int(region.x() * dpr),
            int(region.y() * dpr),
            int(region.width() * dpr),
            int(region.height() * dpr),
        )

    # -- 鼠标 -----------------------------------------------------------

    def _hit_test(self, point: QPoint) -> str:
        """左键按在选区的哪个部位：``''`` 外面 / ``'in'`` 里面 / ``'n'``~``'se'`` 边角。"""
        if self._region is None:
            return ""
        outer = self._region.adjusted(-self.HANDLE, -self.HANDLE, self.HANDLE, self.HANDLE)
        if not outer.contains(point):
            return ""
        edges = ""
        if abs(point.y() - self._region.top()) <= self.HANDLE:
            edges += "n"
        elif abs(point.y() - self._region.bottom()) <= self.HANDLE:
            edges += "s"
        if abs(point.x() - self._region.left()) <= self.HANDLE:
            edges += "w"
        elif abs(point.x() - self._region.right()) <= self.HANDLE:
            edges += "e"
        return edges or "in"

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.RightButton:
            self.close()
            self.cancelled.emit()
            return
        if event.button() != Qt.LeftButton:
            return
        self._press = event.position().toPoint()
        self._moved = False
        self._anchor = QRect(self._region) if self._region is not None else QRect()
        # 工具条按钮优先 —— 压在按钮上时不进入框选/移动/改大小状态
        pressed = self._bar_button_at(self._press)
        if pressed >= 0:
            self._bar_pressed = pressed
            self._mode = None
            self.update()
            return
        self._bar_pressed = -1
        hit = self._hit_test(self._press)
        if hit == "in":
            self._mode = "move"
            self._edges = ""
            self._grab = self._press - self._region.topLeft()  # type: ignore[union-attr]
        elif hit:
            self._mode = "resize"
            self._edges = hit
        else:
            self._mode = "select"
            self._edges = ""
        self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        point = event.position().toPoint()

        if self._mode is None:
            hover = self._bar_button_at(point) if self._region is not None else -1
            if hover != self._bar_hover:
                self._bar_hover = hover
                self.update()
            self._update_cursor(self._hit_test(point) if hover < 0 else "")
            self._track_window(point)
            return

        if not self._moved and (point - self._press).manhattanLength() >= self.DRAG_SLOP:
            self._moved = True

        if self._mode == "select":
            if self._moved:
                self.set_region(QRect(self._press, point).normalized())
        elif self._mode == "move":
            if self._moved:
                self.set_region(QRect(point - self._grab, self._anchor.size()))
        elif self._mode == "resize":
            rect = QRect(self._anchor)
            if "n" in self._edges:
                rect.setTop(point.y())
            if "s" in self._edges:
                rect.setBottom(point.y())
            if "w" in self._edges:
                rect.setLeft(point.x())
            if "e" in self._edges:
                rect.setRight(point.x())
            self.set_region(rect)
        self.update()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() != Qt.LeftButton:
            return
        # 工具条按钮：按下与松开在同一颗上才算点击（标准按钮语义）
        if self._bar_pressed >= 0:
            pressed = self._bar_pressed
            self._bar_pressed = -1
            self.update()
            if self._bar_button_at(event.position().toPoint()) == pressed:
                self._run_bar_action(pressed)
            return
        if self._mode is None:
            return
        mode, moved = self._mode, self._moved
        self._mode = None
        self._moved = False

        if mode == "select":
            if not moved:
                # 单击 = 选中光标底下自动识别到的那个窗口
                if self._auto is not None:
                    self.set_region(self._auto)
            elif self._region is not None and (
                self._region.width() < self.MIN_SIZE
                or self._region.height() < self.MIN_SIZE
            ):
                self.set_region(None)
        self._update_cursor(self._hit_test(event.position().toPoint()))
        self.update()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        """选区内双击 = 完成（原版"截取范围内双击鼠标左键保存图像，结束操作"）。"""
        if event.button() != Qt.LeftButton or self._region is None:
            return
        if self._region.contains(event.position().toPoint()):
            self.confirm()

    def _update_cursor(self, hit: str = "") -> None:
        """光标形状跟着"按下去会干什么"变（外面框选 / 里面挪动 / 边上改大小）。"""
        self.setCursor(self._HANDLE_CURSORS.get(hit, Qt.CrossCursor))

    def _track_window(self, point: QPoint) -> None:
        """更新"光标底下的窗口"高亮。已有选区就不再跟踪。"""
        if self._region is not None:
            if self._auto is not None:
                self._auto = None
                self.update()
            return
        if self._auto is not None and self._auto.contains(point):
            return  # 还在同一个窗口里，不必每次移动都去枚举一遍
        found = desktop_window_rect(
            self.mapToGlobal(point), dpr=self._dpr, skip_pid=os.getpid()
        )
        if found is not None:
            found = found.translated(-self._origin).intersected(self.rect())
            if found.width() < 1 or found.height() < 1:
                found = None
        if found != self._auto:
            self._auto = found
            self.update()

    # -- 键盘 -----------------------------------------------------------

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        key = event.key()
        if key == Qt.Key_Escape:
            self.close()
            self.cancelled.emit()
            return
        if key in (Qt.Key_Return, Qt.Key_Enter):
            self.confirm()
            return

        arrows = {
            Qt.Key_Left: (-1, 0),
            Qt.Key_Right: (1, 0),
            Qt.Key_Up: (0, -1),
            Qt.Key_Down: (0, 1),
        }
        if key not in arrows:
            return
        dx, dy = arrows[key]
        if event.modifiers() & Qt.ShiftModifier:
            # Shift+方向键 = 微调**大小**（官网："增加 Shift 键微调大小"）
            self.grow(dx, dy)
        elif self._region is not None:
            # 方向键 = 微调**位置**
            self.nudge(dx, dy)

    def _finish(self, image: QImage) -> None:
        """先隐藏遮罩再发出结果 —— 顺序反了会看到遮罩残影盖在预览窗上。"""
        self.hide()
        self.captured.emit(image)
        self.close()


class ScreenshotPreview(QDialog):
    """「编辑图片」对话框 —— 截图预览与标注（按官网教程"三、编辑截图"）。

    标题照抄原版（`feiq_intel/strings_utf16.txt` 第 37102 行的 `编辑图片`，
    教程里也是"点击截图区域下方的编辑图片按钮"）。

    **颜色工具条**（教程原文）：

      * "左键点击颜色设置成前景色"
      * "右键点击颜色设置成背景色"

    **工具**（原版字符串表里的工具名：画笔/刷子/橡皮擦/矩形/椭圆/箭头）：
    画笔（细线）、刷子（粗线）、橡皮擦、矩形、椭圆、箭头。

    **填充模式**（原版字符串："点击上方的填充模式按钮可设置填充、不填充、
    渐变填充""在不填充的模式下，同时按 ctrl 键时将用渐变填充"）：
    形状工具受它控制；渐变 = 前景色 → 背景色。

    标注直接画在 QImage 上（每次落笔前先存一份快照用于撤销）。
    """

    #: 颜色工具条 —— 左键设前景色 / 右键设背景色（教程原文）
    PEN_COLORS = ("#ff3b30", "#ffcc00", "#34c759", "#1e88e5", "#ffffff", "#000000")

    #: 工具：(键, 显示名, tooltip)。名字照抄原版字符串表。
    TOOLS = (
        ("pen", tr("画笔"), tr("用选定的颜色和线宽绘制任意曲线")),
        ("brush", tr("刷子"), tr("用指定的形状和大小使用刷子绘图")),
        ("eraser", tr("橡皮擦"), tr("使用选定橡皮擦形状涂去图中的一部分")),
        ("rect", tr("矩形"), tr("用选定的填充模式绘制一个矩形")),
        ("roundrect", tr("圆角矩形"), tr("用选定的填充模式绘制一个圆角矩形")),
        ("ellipse", tr("椭圆"), tr("用选定的填充模式绘制一个椭圆")),
        ("arrow", tr("箭头"), tr("用选定的线宽和线型绘制一个箭头")),
    )

    #: 填充模式：(键, 显示名)。原版："填充、不填充、渐变填充"。
    FILLS = (
        ("none", tr("不填充")),
        ("solid", tr("填充")),
        ("gradient", tr("渐变填充")),
    )

    def __init__(
        self,
        image: QImage,
        parent: Optional[QWidget] = None,
        *,
        send_label: str = "发送",
    ):
        super().__init__(parent)
        self.setWindowTitle(tr("编辑图片"))
        self._base = image
        self._image = image.copy()
        self._fg = QColor(self.PEN_COLORS[0])    # 前景色（左键设置）
        self._bg = QColor(self.PEN_COLORS[-1])   # 背景色（右键设置）
        self._width = 3
        self._tool = "pen"
        self._fill = "none"
        self._drawing = False
        self._last: Optional[QPoint] = None
        self._origin: Optional[QPoint] = None    # 形状工具的起点
        self._shape_base: Optional[QImage] = None  # 形状拖动中的底图快照
        self._erase = False
        self._saved_path: Optional[str] = None
        self._chip_colors: dict[QLabel, QColor] = {}

        layout = QVBoxLayout(self)
        layout.setSpacing(6)

        self.canvas = QLabel()
        self.canvas.setAlignment(Qt.AlignCenter)
        self.canvas.setMinimumSize(320, 200)
        self.canvas.setMouseTracking(True)
        self.canvas.installEventFilter(self)
        layout.addWidget(self.canvas, 1)

        # -- 工具条（画笔/刷子/橡皮/矩形/圆角矩形/椭圆/箭头 + 填充模式） --
        bar = QHBoxLayout()
        bar.setSpacing(4)
        self._tool_buttons: dict[str, QPushButton] = {}
        for key, name, tip in self.TOOLS:
            btn = QPushButton(name)
            btn.setFlat(True)
            btn.setCheckable(True)
            btn.setToolTip(tip)
            btn.clicked.connect(lambda _=False, k=key: self._set_tool(k))
            bar.addWidget(btn)
            self._tool_buttons[key] = btn

        self._fill_buttons: dict[str, QPushButton] = {}
        for key, name in self.FILLS:
            btn = QPushButton(name)
            btn.setFlat(True)
            btn.setCheckable(True)
            btn.setToolTip(
                tr("形状的填充模式；不填充时按住 Ctrl 拖动 = 渐变填充")
            )
            btn.clicked.connect(lambda _=False, k=key: self._set_fill(k))
            bar.addWidget(btn)
            self._fill_buttons[key] = btn

        for width, label in ((2, "细"), (5, "中"), (10, "粗")):
            btn = QPushButton(label)
            btn.setFlat(True)
            btn.setToolTip(tr('线宽 {0}px（画笔/刷子/橡皮擦/形状描边通用）').format(width))
            btn.clicked.connect(lambda _=False, w=width: self._set_width(w))
            bar.addWidget(btn)

        undo = QPushButton(tr("撤销标注"))
        undo.clicked.connect(self._undo)
        bar.addWidget(undo)

        bar.addStretch(1)

        save = QPushButton(tr("保存…"))
        save.clicked.connect(self._save)
        bar.addWidget(save)

        copy = QPushButton(tr("复制到剪贴板"))
        copy.clicked.connect(self._copy)
        bar.addWidget(copy)

        self.send_btn = QPushButton(send_label)
        self.send_btn.setObjectName("primary")
        self.send_btn.clicked.connect(self._accept)
        bar.addWidget(self.send_btn)

        layout.addLayout(bar)

        # -- 颜色工具条（教程："左键点击颜色设置成前景色，右键点击颜色设置成背景色"） --
        colors = QHBoxLayout()
        colors.setSpacing(4)
        self._fg_swatch = self._make_swatch("前景色")
        self._bg_swatch = self._make_swatch("背景色")
        colors.addWidget(self._fg_swatch)
        colors.addWidget(self._bg_swatch)
        colors.addSpacing(8)
        for color in self.PEN_COLORS:
            chip = QLabel()
            chip.setFixedSize(22, 22)
            chip.setStyleSheet(
                f"background-color:{color};border:1px solid #999;"
            )
            chip.setToolTip(
                tr('颜色 {0}\n左键点击 = 设为前景色\n右键点击 = 设为背景色').format(color)
            )
            chip.setContextMenuPolicy(Qt.CustomContextMenu)
            # 左键：customContextMenuRequested 不触发，用 mousePress 事件过滤器
            chip.installEventFilter(self)
            chip.setAttribute(Qt.WA_StyledBackground, True)
            self._chip_colors[chip] = QColor(color)
            colors.addWidget(chip)
        colors.addStretch(1)
        self._fg_label = QLabel()
        self._bg_label = QLabel()
        colors.addWidget(self._fg_label)
        colors.addWidget(self._bg_label)
        layout.addLayout(colors)

        self._history: list[QImage] = []
        self._sync_tool_buttons()
        # ★★ 1.9.58（§2.212）：**初始尺寸按图片来**。
        #
        #   以前不设尺寸，窗口按 sizeHint 开出来 —— 而 sizeHint 里的画布只有
        #   最小尺寸（320×200），于是开窗高度只有五百多，画布被压扁，
        #   `_fit_pixmap()` 按高度等比缩，1280×868 的图只画成 640×434，
        #   比聊天区里看到的还小（用户原话）。
        #   现在按图片尺寸开窗（最多占屏幕 85%×75%），画布高度够，图就按原尺寸画。
        self._resize_for_image(image)
        self._refresh()

    def _resize_for_image(self, image: QImage) -> None:
        """按图片尺寸给窗口一个合理的初始大小（不超过屏幕可用区域的 85%/75%）。"""
        screen = QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen is not None else QRect(0, 0, 1600, 900)
        target_w = min(max(image.width(), 640), int(avail.width() * 0.85))
        target_h = min(max(image.height(), 420), int(avail.height() * 0.75))
        # 工具条 / 颜色条 / 底排加起来约 150~190 px
        self.resize(target_w + 40, target_h + 180)

    # ------------------------------------------------------------------

    def _make_swatch(self, tip: str) -> QLabel:
        swatch = QLabel()
        swatch.setFixedSize(26, 26)
        swatch.setToolTip(tip)
        swatch.setStyleSheet("border:1px solid #666;background:#ffffff;")
        return swatch

    def eventFilter(self, obj, event):  # noqa: N802
        """画布上画图 + 颜色块上左/右键设前景/背景色。"""
        if obj is self.canvas:
            # ★ 1.9.53（§2.206）：画布尺寸一变就重新按新尺寸缩放，
            #   否则拖动窗口后图还是按老尺寸画的，坐标又会错位。
            if event.type() == QEvent.Resize:
                if not getattr(self, "_resizing", False):
                    self._resizing = True
                    try:
                        self._refresh()
                    finally:
                        self._resizing = False
                return False
            return self._canvas_event(event)
        if obj in self._chip_colors:
            color = self._chip_colors[obj]
            if event.type() == QEvent.MouseButtonPress:
                if event.button() == Qt.LeftButton:
                    self._set_fg(color)   # 教程："左键点击颜色设置成前景色"
                elif event.button() == Qt.RightButton:
                    self._set_bg(color)   # 教程："右键点击颜色设置成背景色"
                return True
        return super().eventFilter(obj, event)

    def _canvas_event(self, event) -> bool:
        etype = event.type()
        shape_tools = ("rect", "roundrect", "ellipse", "arrow")
        if etype == QEvent.MouseButtonPress and event.button() in (
            Qt.LeftButton, Qt.RightButton
        ):
            self._history.append(self._image.copy())
            self._drawing = True
            point = self._map_point(event.position().toPoint())
            self._origin = point
            self._last = point
            self._shape_base = (
                self._image.copy() if self._tool in shape_tools else None
            )
            # 右键拖 = 用**背景色**画（画笔/刷子）；形状不受影响
            self._erase = self._tool == "eraser" or (
                self._tool in ("pen", "brush") and event.button() == Qt.RightButton
            )
            return True
        if etype == QEvent.MouseMove and self._drawing:
            point = self._map_point(event.position().toPoint())
            if self._tool in ("rect", "roundrect", "ellipse", "arrow"):
                self._preview_shape(point)
            elif self._tool == "eraser":
                self._erase_at(point)
            else:
                self._draw_line(self._last, point)
            self._last = point
            return True
        if etype == QEvent.MouseButtonRelease:
            if self._drawing and self._tool in (
                "rect", "roundrect", "ellipse", "arrow"
            ):
                self._commit_shape(self._map_point(event.position().toPoint()))
            self._drawing = False
            self._last = None
            self._origin = None
            self._shape_base = None
            return True
        return False

    # -- 绘图 ------------------------------------------------------------

    def _active_color(self) -> QColor:
        """当前落笔色：橡皮 = 抠回底图近似色不可行，改用背景色；右键拖 = 背景色。"""
        return self._bg if getattr(self, "_erase", False) else self._fg

    def _paint_shape(
        self, painter: QPainter, a: QPoint, b: QPoint
    ) -> None:
        """在 ``painter`` 上画当前工具的形状（含填充模式）。"""
        rect = QRect(a, b).normalized()
        pen = QPen(self._fg, self._width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        painter.setPen(pen)
        fill = "gradient" if (
            self._fill == "gradient"
            or (self._fill == "none" and self._ctrl_held())
        ) else ("solid" if self._fill == "solid" else None)
        if fill is not None:
            if fill == "solid":
                painter.setBrush(self._bg)
            else:
                gradient = QLinearGradient(a, b)
                gradient.setColorAt(0.0, self._fg)
                gradient.setColorAt(1.0, self._bg)
                painter.setBrush(gradient)
        else:
            painter.setBrush(Qt.NoBrush)
        tool = self._tool
        if tool == "rect":
            painter.drawRect(rect)
        elif tool == "roundrect":
            painter.drawRoundedRect(rect, 8, 8)
        elif tool == "ellipse":
            painter.drawEllipse(rect)
        elif tool == "arrow":
            painter.drawLine(a, b)
            # 箭头头部：两根短线，长度与线宽挂钩
            self._draw_arrow_head(painter, a, b)

    def _draw_arrow_head(self, painter: QPainter, a: QPoint, b: QPoint) -> None:
        import math

        angle = math.atan2(b.y() - a.y(), b.x() - a.x())
        length = max(10, self._width * 4)
        for delta in (math.radians(150), math.radians(-150)):
            tip = QPoint(
                int(b.x() + length * math.cos(angle + delta)),
                int(b.y() + length * math.sin(angle + delta)),
            )
            painter.drawLine(b, tip)

    def _preview_shape(self, point: QPoint) -> None:
        """形状拖动中：先铺回底图快照，再画一遍当前形状（橡皮筋效果）。"""
        if self._shape_base is None or self._origin is None:
            return
        self._image = self._shape_base.copy()
        painter = QPainter(self._image)
        try:
            painter.setRenderHint(QPainter.Antialiasing, True)
            self._paint_shape(painter, self._origin, point)
        finally:
            painter.end()
        self._refresh()

    def _commit_shape(self, point: QPoint) -> None:
        if self._shape_base is None or self._origin is None:
            return
        self._image = self._shape_base.copy()
        painter = QPainter(self._image)
        try:
            painter.setRenderHint(QPainter.Antialiasing, True)
            self._paint_shape(painter, self._origin, point)
        finally:
            painter.end()
        self._refresh()

    def _ctrl_held(self) -> bool:
        """原版："在不填充的模式下，同时按 ctrl 键时将用渐变填充"。"""
        return bool(QGuiApplication.keyboardModifiers() & Qt.ControlModifier)

    def _erase_at(self, point: QPoint) -> None:
        """橡皮擦：以背景色画一个粗圆点（把图涂掉）。"""
        painter = QPainter(self._image)
        try:
            painter.setPen(Qt.NoPen)
            painter.setBrush(self._bg)
            radius = max(6, self._width * 3)
            painter.drawEllipse(point, radius, radius)
        finally:
            painter.end()
        self._refresh()

    def _map_point(self, point: QPoint) -> QPoint:
        """把控件坐标映射回原图像素坐标。

        ★★ 1.9.53（§2.206）：**必须减掉居中偏移**。画布是 ``QLabel`` +
        ``AlignCenter``，pixmap 在标签里是**居中**画的：标签比图大时左上角是
        ``((标签宽-图宽)/2, (标签高-图高)/2)``，标签比图小时是**负数**（图被居中
        裁掉两边）。以前这里直接把控件坐标当图像坐标（只按 pixmap/原图的尺寸比
        缩放），于是"标注点"和"鼠标落点"整体错位 —— 用户看到的就是
        「编辑点和鼠标落点不是一个位置」。
        """
        shown = self.canvas.pixmap()
        if shown is None or shown.width() == 0:
            return point
        area = self.canvas.size()
        ox = (area.width() - shown.width()) // 2
        oy = (area.height() - shown.height()) // 2
        sx = self._image.width() / shown.width()
        sy = self._image.height() / shown.height()
        x = int((point.x() - ox) * sx)
        y = int((point.y() - oy) * sy)
        # 画布比图大时鼠标可以落在图外，钳到图像边界，别画出负坐标
        x = max(0, min(self._image.width() - 1, x))
        y = max(0, min(self._image.height() - 1, y))
        return QPoint(x, y)

    def _draw_line(self, a: Optional[QPoint], b: QPoint) -> None:
        if a is None:
            return
        painter = QPainter(self._image)
        try:
            painter.setRenderHint(QPainter.Antialiasing, True)
            width = self._width * (3 if self._tool == "brush" else 1)
            pen = QPen(self._active_color(), width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
            painter.setPen(pen)
            painter.drawLine(a, b)
        finally:
            painter.end()
        self._refresh()

    def _fit_pixmap(self) -> QPixmap:
        """当前图按画布尺寸等比缩好（只缩不放）的 pixmap。

        ★ 1.9.53（§2.206）：以前直接 `setPixmap(原尺寸)` —— 1280 宽的图塞进
        900 宽的标签会被**居中裁掉两边**，标注只能在看得见的那块上画。
        """
        pix = QPixmap.fromImage(self._image)
        area = self.canvas.size()
        if area.width() > 16 and area.height() > 16 and (
            pix.width() > area.width() or pix.height() > area.height()
        ):
            pix = pix.scaled(area, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        return pix

    def _refresh(self) -> None:
        self.canvas.setPixmap(self._fit_pixmap())
        self._fg_swatch.setStyleSheet(
            f"background-color:{self._fg.name()};border:2px solid #666;"
        )
        self._bg_swatch.setStyleSheet(
            f"background-color:{self._bg.name()};border:1px dashed #666;"
        )
        self._fg_label.setText(tr('前景 {0}').format(self._fg.name()))
        self._bg_label.setText(tr('背景 {0}').format(self._bg.name()))

    def _set_tool(self, key: str) -> None:
        self._tool = key
        self._sync_tool_buttons()

    def _set_fill(self, key: str) -> None:
        self._fill = key
        self._sync_tool_buttons()

    def _sync_tool_buttons(self) -> None:
        for key, btn in self._tool_buttons.items():
            btn.setChecked(key == self._tool)
        shape_on = self._tool in ("rect", "roundrect", "ellipse", "arrow")
        for key, btn in self._fill_buttons.items():
            btn.setEnabled(shape_on)
            btn.setChecked(shape_on and key == self._fill)

    def _set_fg(self, color: QColor) -> None:
        self._fg = QColor(color)
        self._refresh()

    def _set_bg(self, color: QColor) -> None:
        self._bg = QColor(color)
        self._refresh()

    def _set_width(self, width: int) -> None:
        self._width = width

    def _undo(self) -> None:
        if self._history:
            self._image = self._history.pop()
            self._refresh()

    def _copy(self) -> None:
        QGuiApplication.clipboard().setImage(self._image)

    def _save(self) -> None:
        default = tr('截图-{0}.png').format(time.strftime('%Y%m%d-%H%M%S'))
        target, _ = QFileDialog.getSaveFileName(self, tr("保存截图"), default, "PNG 图片 (*.png)")
        if not target:
            return
        if self._image.save(target, "PNG"):
            self._saved_path = target
            QMessageBox.information(self, tr("已保存"), target)
        else:
            QMessageBox.warning(self, tr("保存失败"), tr("无法写入文件，请换个位置试试。"))

    def _accept(self) -> None:
        self.accept()

    # ------------------------------------------------------------------

    def result_image(self) -> QImage:
        return self._image

    def export_to_temp_png(self) -> Optional[str]:
        """把截图落到临时文件，供文件传输使用。"""
        return save_image_to_temp(self._image)


def save_image_to_temp(image: QImage, folder: str = "",
                       prefix: str = "截图") -> Optional[str]:
    """把图像写成 PNG，返回路径（失败返回 None）。

    默认落在系统临时目录下的 ``linx-screenshots``，文件名带时分秒，
    同一次会话里连续截图不会互相覆盖。
    传了 ``folder`` 就存那儿 —— 截图现在要**长期留着**（聊天记录里重开
    程序还得显示这张图），所以发图前会再存一份到图片目录（§2.14）。

    ``prefix`` 默认「截图」；剪贴板粘贴进来的是「粘贴-…」（§2.172）。
    同一秒里连存两张会重名，以前会**直接盖掉前一张**（粘贴连点两下就只剩
    一张图），现在重名就加序号。
    """
    if not folder:
        folder = os.path.join(tempfile.gettempdir(), "linx-screenshots")
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        return None
    stem = f"{prefix}-{time.strftime('%Y%m%d-%H%M%S')}"
    path = os.path.join(folder, stem + ".png")
    serial = 2
    while os.path.exists(path) and serial <= 999:
        path = os.path.join(folder, f"{stem}-{serial}.png")
        serial += 1
    return path if image.save(path, "PNG") else None


def take_screenshot(parent: Optional[QWidget] = None) -> Optional[QImage]:
    """交互式截图，按官网教程的完整流程走。返回最终图像（取消则 ``None``）。

    * 「确定完成 / 选区内双击 / 回车」→ 图像**直接拷贝进剪贴板**并返回
      （教程："按确定完成按钮，这时图片已拷贝进了剪切板或者直接插入到了
      聊天输入框中，也可以按 ctrl+v 粘贴到你需要的地方"）；
    * 「编辑图片」→ 先打开「编辑图片」对话框，编辑完成后同样拷进剪贴板；
    * 「保存」→ 图像已落盘，返回 ``None``（流程结束，不插入输入框）。

    调用方需要先隐藏自己的窗口，否则会把界面本身截进去。
    """
    overlay = ScreenshotOverlay(parent)
    state: dict[str, object] = {"image": None, "edit": False, "end": ""}
    log.info("截图：遮罩已创建（screen=%s，抓屏%s）",
             overlay._screen.name(),                      # noqa: SLF001 - 排障用
             tr("失败") if overlay._full.isNull() else tr("成功"))  # noqa: SLF001

    def _on_captured(image: QImage) -> None:
        state["image"] = image
        state["edit"] = False

    def _on_edit(image: QImage) -> None:
        state["image"] = image
        state["edit"] = True

    overlay.captured.connect(_on_captured)
    overlay.editRequested.connect(_on_edit)
    loop = QEventLoop()

    def _quitter(tag: str):
        """退出事件循环时记下"是谁结束的" —— 挂死时日志能定位到卡点。"""
        def _on_signal(*_args) -> None:
            state["end"] = tag
            loop.quit()
        return _on_signal

    for _sig, _tag in (
        (overlay.captured, "captured"),
        (overlay.editRequested, "editRequested"),
        (overlay.saved, "saved"),
        (overlay.cancelled, "cancelled"),
        (overlay.destroyed, "destroyed"),
    ):
        _sig.connect(_quitter(_tag))

    overlay.showFullScreen()
    overlay.raise_()
    overlay.activateWindow()
    log.info("截图：遮罩已显示（isVisible=%s）", overlay.isVisible())

    # ★★ 1.9.13（§2.153）**遮罩没真显示就立刻放弃**。
    #   以前这里是无条件 ``loop.exec()``：遮罩被平台藏掉时（见 __init__ 里
    #   Qt.Tool 那段），事件循环永远等不到 captured/cancelled ⇒ 主线程挂死，
    #   用户看到的就是"连截图都截不了了"，只能杀进程。
    if not overlay.isVisible():
        log.error("截图遮罩未能显示（showFullScreen 无效），放弃本次截图")
        overlay.deleteLater()
        return None

    def _still_visible() -> None:
        """显示 250ms 后再复核：平台可能因应用失活把窗口藏掉。"""
        try:
            shown = overlay.isVisible()
            handle = overlay.windowHandle()
            exposed = True if handle is None else handle.isExposed()
        except RuntimeError:                # 遮罩已被销毁 —— 正常流程，别管
            return
        if (not shown or not exposed) and loop.isRunning():
            log.error(
                "截图遮罩没能真正露面（isVisible=%s isExposed=%s），放弃本次截图",
                shown, exposed,
            )
            loop.quit()

    QTimer.singleShot(250, _still_visible)
    loop.exec()
    log.info("截图：事件循环退出（结束原因=%s）", state["end"] or "超时兜底")

    image = state["image"]
    if not isinstance(image, QImage) or image.isNull():
        return None

    if state["edit"]:
        preview = ScreenshotPreview(image, parent)
        if preview.exec() != QDialog.Accepted:
            return None
        image = preview.result_image()

    # 教程原文：完成后图片已拷贝进剪贴板（或已插入聊天输入框）
    QGuiApplication.clipboard().setImage(image)
    return image
