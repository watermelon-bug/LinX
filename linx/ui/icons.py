"""界面图标：自绘矢量图 + 原版位图两套。

主界面骨架（标题栏、图标行、底排、搜索框）上的图标**优先用原版位图**
—— 见 :func:`bitmap`，资源来自 `linx/assets/orig/`，是从原版 1:1 截图里
逐像素抠出来的，颜色和形状与原版逐像素一致。自绘那套用来兜底：
资源缺失、换肤需要变色的场景、以及原版没有的图标。

自绘部分：每个图标是一个画法函数 ``(painter)``，统一约定在 **16x16 的逻辑坐标系**
里作画，由 :func:`icon` 负责建 pixmap、按设备像素比放大、设抗锯齿、并给 hover
态换一个更亮的颜色。描边颜色取自 ``painter`` 当前的 pen，所以画法函数自己不用
关心配色。

外部只需要 :func:`icon` / :func:`bitmap_icon`：

    btn.setIcon(icon("file", palette.text_muted))
    btn.setIcon(bitmap_icon("btn-settings"))
"""

from __future__ import annotations

import os
import sys
from typing import Callable, Optional

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QIcon,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import QApplication

#: 逻辑尺寸：所有画法函数都在这个坐标系里作画
CANVAS = 16.0

#: 描边宽度（逻辑单位）
STROKE = 1.3


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------


def _pen(color: QColor, width: float = STROKE) -> QPen:
    pen = QPen(color)
    pen.setWidthF(width)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    return pen


def _dot(p: QPainter, cx: float, cy: float, r: float = 1.2) -> None:
    """用当前 pen 的颜色画一个实心小圆（眼睛、调色点……），画完恢复画笔。"""
    old_pen = p.pen()
    old_brush = p.brush()
    p.setPen(Qt.NoPen)
    p.setBrush(old_pen.color())
    p.drawEllipse(QPointF(cx, cy), r, r)
    p.setPen(old_pen)
    p.setBrush(old_brush)


def _poly(p: QPainter, points: list[tuple[float, float]], *, close: bool = False) -> None:
    path = QPainterPath()
    path.moveTo(*points[0])
    for x, y in points[1:]:
        path.lineTo(x, y)
    if close:
        path.closeSubpath()
    p.drawPath(path)


def _arrow_head(p: QPainter, x: float, y: float, *, direction: str, size: float = 2.6) -> None:
    """一个简易箭头头部（``direction`` 取 ``left`` / ``right`` / ``up`` / ``down``）。"""
    s = size
    if direction == "right":
        pts = [(x - s, y - s), (x, y), (x - s, y + s)]
    elif direction == "left":
        pts = [(x + s, y - s), (x, y), (x + s, y + s)]
    elif direction == "up":
        pts = [(x - s, y + s), (x, y), (x + s, y + s)]
    else:
        pts = [(x - s, y - s), (x, y), (x + s, y - s)]
    _poly(p, pts)


# --------------------------------------------------------------------------
# 画法
#
# 约定：只使用 painter 当前的 pen；要填色时显式用 _dot / setBrush。
# --------------------------------------------------------------------------


def _draw_smiley(p: QPainter) -> None:
    p.drawEllipse(QRectF(1.4, 1.4, 13.2, 13.2))
    _dot(p, 5.6, 6.4, 1.15)
    _dot(p, 10.4, 6.4, 1.15)
    p.drawArc(QRectF(4.6, 5.2, 6.8, 6.6), 200 * 16, 140 * 16)


def _draw_font(p: QPainter) -> None:
    font = QFont()
    font.setPixelSize(12)
    font.setBold(True)
    p.setFont(font)
    p.drawText(QRectF(0, -0.6, CANVAS, 14), Qt.AlignCenter, "A")
    p.drawLine(QPointF(4.2, 13.6), QPointF(11.8, 13.6))


def _draw_palette(p: QPainter) -> None:
    p.drawEllipse(QRectF(1.6, 1.6, 12.8, 12.8))
    p.setBrush(QColor("#e53935"))
    p.setPen(Qt.NoPen)
    p.drawEllipse(QPointF(6.0, 6.2), 1.35, 1.35)
    p.setBrush(QColor("#43a047"))
    p.drawEllipse(QPointF(10.0, 6.2), 1.35, 1.35)
    p.setBrush(QColor("#1e88e5"))
    p.drawEllipse(QPointF(8.0, 10.2), 1.35, 1.35)
    p.setBrush(Qt.NoBrush)


def _draw_face(p: QPainter) -> None:
    """自定义表情图（一张小相片）。"""
    p.drawRect(QRectF(1.8, 2.6, 12.4, 10.8))
    _dot(p, 5.4, 6.0, 1.15)
    _poly(p, [(2.4, 12.8), (6.4, 8.6), (8.8, 11.2), (11.0, 9.4), (13.6, 12.8)])


def _draw_file(p: QPainter) -> None:
    _poly(
        p,
        [
            (3.4, 1.6),
            (9.2, 1.6),
            (12.6, 5.0),
            (12.6, 14.4),
            (3.4, 14.4),
        ],
        close=True,
    )
    _poly(p, [(9.2, 1.6), (9.2, 5.0), (12.6, 5.0)])


def _draw_folder(p: QPainter) -> None:
    _poly(
        p,
        [
            (1.6, 13.2),
            (1.6, 3.2),
            (6.2, 3.2),
            (7.8, 5.2),
            (14.4, 5.2),
            (14.4, 13.2),
        ],
        close=True,
    )
    p.drawLine(QPointF(1.6, 7.6), QPointF(14.4, 7.6))


def _draw_share(p: QPainter) -> None:
    """文件共享（底排 行1-2，§2.84）。

    原版那颗是**彩色位图**：橙色文件夹 + 左下角一块蓝色角标（"这个文件夹
    共享出去了"）。我们全套图标是单色矢量，所以照它的**造型**画 ——
    文件夹 + 左下角一块小角标，远看形状对得上，换皮肤后又统一。
    """
    _poly(
        p,
        [
            (1.6, 13.2),
            (1.6, 3.2),
            (6.2, 3.2),
            (7.8, 5.2),
            (14.4, 5.2),
            (14.4, 13.2),
        ],
        close=True,
    )
    p.drawLine(QPointF(1.6, 7.6), QPointF(14.4, 7.6))
    # 左下的角标（原版那块蓝）
    p.drawRect(QRectF(1.0, 10.2, 5.2, 4.6))


def _draw_screenshot(p: QPainter) -> None:
    pen = p.pen()
    dashed = QPen(pen)
    dashed.setStyle(Qt.DashLine)
    dashed.setDashPattern([2.2, 1.6])
    p.setPen(dashed)
    p.drawRect(QRectF(1.8, 3.0, 12.4, 10.0))
    p.setPen(pen)
    _poly(p, [(6.0, 6.0), (10.4, 8.0), (6.0, 10.0)], close=True)


def _draw_caret_down(p: QPainter) -> None:
    """▾ —— 下拉箭头（截图旁边那颗**独立**的小三角，§2.175 / §2.176）。

    ★ 画满画布：16 单位里占 x 1.0~15.0、y 3.4~13.6，14px 图标下还剩 ~12px 宽、
    9px 高。第一版是 2.6~13.4 / 4.4~12.6（13px 图标下只剩 8.8×6.7），
    用户真机上反馈「剪刀出来了，小箭头呢？」—— 就是这个尺寸在 22px 一行里
    远看只是一个点，加上抗锯齿边缘发灰，跟"没有"没区别。
    """
    p.save()
    p.setBrush(p.pen().color())   # 实心三角：pixmap() 默认 NoBrush
    _poly(p, [(1.0, 3.4), (15.0, 3.4), (8.0, 13.6)], close=True)
    p.restore()


def _draw_scissors(p: QPainter) -> None:
    """剪刀 —— 各聊天窗「截图」那颗（§2.175，用户要求换成剪刀）。

    16×16 画布：握环在左侧，刀身两片是**实心细长四边形**（只描边会画成"8K"
    那种两条细线），尖端伸到右上 / 右下。笔画比其它图标略粗（1.5）：17px 下
    细线会被抗锯齿糊掉，两个握环也会粘成一个"8"。
    """
    p.save()
    pen = QPen(p.pen())
    pen.setWidthF(1.5)
    p.setPen(pen)
    p.setBrush(pen.color())
    _poly(p, [(6.2, 9.2), (14.2, 2.2), (14.2, 4.1), (7.4, 10.3)], close=True)
    _poly(p, [(6.2, 6.8), (14.2, 13.8), (14.2, 11.9), (7.4, 5.7)], close=True)
    p.setBrush(Qt.NoBrush)
    p.drawEllipse(QRectF(0.8, 8.9, 4.2, 4.2))
    p.drawEllipse(QRectF(0.8, 2.9, 4.2, 4.2))
    p.drawLine(QPointF(4.8, 10.4), QPointF(7.4, 8.7))
    p.drawLine(QPointF(4.8, 5.4), QPointF(7.4, 7.1))
    p.restore()


def _draw_knock(p: QPainter) -> None:
    _poly(
        p,
        [
            (9.6, 1.4),
            (4.4, 8.6),
            (7.4, 8.6),
            (6.4, 14.6),
            (11.8, 7.2),
            (8.6, 7.2),
        ],
        close=True,
    )


def _draw_clock(p: QPainter) -> None:
    p.drawEllipse(QRectF(1.8, 1.8, 12.4, 12.4))
    p.drawLine(QPointF(8.0, 8.0), QPointF(8.0, 4.4))
    p.drawLine(QPointF(8.0, 8.0), QPointF(10.8, 9.6))


def _draw_eraser(p: QPainter) -> None:
    _poly(
        p,
        [(2.0, 11.4), (9.0, 4.4), (13.4, 8.8), (6.4, 15.8)],
        close=True,
    )
    p.drawLine(QPointF(5.5, 7.9), QPointF(9.9, 12.3))
    p.drawLine(QPointF(3.2, 15.6), QPointF(13.6, 15.6))


def _draw_save(p: QPainter) -> None:
    p.drawRect(QRectF(2.2, 2.2, 11.6, 11.6))
    p.drawRect(QRectF(5.4, 2.2, 5.2, 4.0))
    p.drawRect(QRectF(4.6, 9.6, 6.8, 4.2))


def _draw_image(p: QPainter) -> None:
    p.drawRect(QRectF(1.8, 3.2, 12.4, 9.6))
    _dot(p, 5.8, 6.4, 1.25)
    _poly(p, [(2.6, 12.4), (6.6, 8.2), (9.0, 10.8), (11.2, 8.8), (13.4, 12.4)])


def _draw_transfer(p: QPainter) -> None:
    p.drawLine(QPointF(2.6, 5.6), QPointF(12.0, 5.6))
    _arrow_head(p, 12.4, 5.6, direction="right", size=2.3)
    p.drawLine(QPointF(13.4, 10.6), QPointF(4.0, 10.6))
    _arrow_head(p, 3.6, 10.6, direction="left", size=2.3)


def _draw_clip(p: QPainter) -> None:
    """剪贴板 / 复制。

    以前画的是**回形针**（上下两个半圆 + 两条竖线），在 17px 下缩成一个
    竖直胶囊 —— 远看就是个"空 O"，谁也认不出是"复制"。改成一眼可辨的
    剪贴板：板身圆角矩形 + 顶部夹子 + 两条内容线。
    """
    p.drawRoundedRect(QRectF(3.0, 2.6, 10.0, 11.6), 1.4, 1.4)
    # 顶部夹子（比板身窄、压在上边）
    p.drawRoundedRect(QRectF(5.6, 1.0, 4.8, 3.0), 1.0, 1.0)
    # 两条内容线
    p.drawLine(QPointF(5.4, 7.0), QPointF(10.6, 7.0))
    p.drawLine(QPointF(5.4, 10.0), QPointF(9.2, 10.0))


def _draw_chevron_left(p: QPainter) -> None:
    _poly(p, [(10.2, 2.8), (5.4, 8.0), (10.2, 13.2)])


def _draw_chevron_right(p: QPainter) -> None:
    _poly(p, [(5.8, 2.8), (10.6, 8.0), (5.8, 13.2)])


def _draw_search(p: QPainter) -> None:
    p.drawEllipse(QRectF(2.0, 2.0, 8.8, 8.8))
    p.drawLine(QPointF(10.1, 10.1), QPointF(14.0, 14.0))


def _draw_check(p: QPainter) -> None:
    """分组标题前的对勾（原版分组图标）。"""
    _poly(p, [(3.0, 8.4), (6.4, 11.8), (13.0, 4.2)])


def _draw_group_disc(p: QPainter, *, expanded: bool) -> None:
    """分组标题前的**绿色实心圆 + 白色三角**（§2.15 照原版采样重画）。

    原版分组行前面根本不是对勾 —— 那是个绿色小圆盘，里面一个白色三角，
    展开时朝下、折叠时朝右。之前按"绿色对勾"画，远看像，近看完全是两样。
    """
    color = p.pen().color()
    p.setPen(Qt.NoPen)
    # 原版是**垂直渐变**圆盘，不是纯色 —— 逐像素采样自原版截图：
    # 顶部 #60d046、底部 #53b125，三角是近白 #f6f7fc（见 §2.18）。
    grad = QLinearGradient(0.0, 0.4, 0.0, 15.6)
    grad.setColorAt(0.0, QColor("#60d046"))
    grad.setColorAt(1.0, QColor("#53b125"))
    p.setBrush(QBrush(grad))
    # 半径 7.6/16 → 在 12px 的 iconSize 下正好是 11.4px 直径，与原版实测的
    # 12px 圆盘（客户区 x4..15）一致。半径写 6.0 会缩成 9px，明显偏小。
    p.drawEllipse(QPointF(8.0, 8.0), 7.6, 7.6)
    p.setBrush(QColor("#f6f7fc"))
    if expanded:
        _poly(p, [(4.3, 5.9), (11.7, 5.9), (8.0, 10.6)], close=True)
    else:
        _poly(p, [(5.9, 4.3), (5.9, 11.7), (10.6, 8.0)], close=True)
    p.setBrush(Qt.NoBrush)


def _draw_group_down(p: QPainter) -> None:
    _draw_group_disc(p, expanded=True)


def _draw_group_right(p: QPainter) -> None:
    _draw_group_disc(p, expanded=False)


def _draw_menu(p: QPainter) -> None:
    for y in (4.2, 8.0, 11.8):
        p.drawLine(QPointF(2.8, y), QPointF(13.2, y))


def _draw_refresh(p: QPainter) -> None:
    p.drawArc(QRectF(2.6, 2.6, 10.8, 10.8), 40 * 16, 280 * 16)
    _poly(p, [(11.6, 1.4), (13.4, 4.6), (10.0, 5.2)], close=True)


def _draw_message(p: QPainter) -> None:
    """对话气泡。"""
    p.drawRoundedRect(QRectF(1.8, 2.4, 12.4, 9.2), 2.6, 2.6)
    _poly(p, [(4.8, 11.4), (4.8, 14.4), (7.8, 11.4)], close=True)


def _draw_chat_group(p: QPainter) -> None:
    """两个叠在一起的气泡 —— 原版图标行第 2 颗（「创建或搜索群」，§2.17）。

    原版那颗是"后面一个大气泡 + 前面一个偏右下的小气泡"（还带一个下拉三角）。
    这里画成同样的错位双气泡，尺寸压小一点，13px 下也分得开。
    """
    p.drawRoundedRect(QRectF(1.2, 1.6, 10.0, 7.4), 2.2, 2.2)
    _poly(p, [(3.4, 9.0), (3.4, 11.4), (5.8, 9.0)], close=True)
    p.drawRoundedRect(QRectF(6.4, 6.2, 8.4, 6.2), 2.0, 2.0)


def _draw_globe(p: QPainter) -> None:
    """地球 —— 原版图标行第 4 颗（广播上线 / 刷新，§2.17）。

    圆 + 一条赤道 + 一条经线，是"局域网广播"最直白的图形。
    """
    p.drawEllipse(QRectF(1.8, 1.8, 12.4, 12.4))
    p.drawLine(QPointF(2.2, 8.0), QPointF(13.8, 8.0))
    p.drawEllipse(QRectF(5.2, 1.8, 5.6, 12.4))


def _draw_help(p: QPainter) -> None:
    p.drawEllipse(QRectF(1.8, 1.8, 12.4, 12.4))
    font = QFont()
    font.setPixelSize(10)
    font.setBold(True)
    p.setFont(font)
    p.drawText(QRectF(1.8, 1.2, 12.4, 12.4), Qt.AlignCenter, "?")


def _draw_close(p: QPainter) -> None:
    p.drawLine(QPointF(4.2, 4.2), QPointF(11.8, 11.8))
    p.drawLine(QPointF(11.8, 4.2), QPointF(4.2, 11.8))


def _draw_bulb(p: QPainter) -> None:
    """提示条上的小灯泡。"""
    p.drawEllipse(QRectF(4.4, 1.6, 7.2, 8.2))
    p.drawLine(QPointF(6.6, 11.6), QPointF(9.4, 11.6))
    p.drawLine(QPointF(7.0, 13.8), QPointF(9.0, 13.8))


def _draw_person(p: QPainter) -> None:
    p.drawEllipse(QRectF(5.6, 1.8, 4.8, 4.8))
    p.drawArc(QRectF(3.2, 8.8, 9.6, 7.6), 0 * 16, 180 * 16)


def _draw_users(p: QPainter) -> None:
    """两个人（分组广播 / 群）。"""
    p.drawEllipse(QRectF(2.4, 2.6, 6.0, 6.0))
    p.drawArc(QRectF(1.0, 8.4, 8.8, 6.8), 0 * 16, 180 * 16)
    p.drawArc(QRectF(8.8, 5.4, 5.6, 5.6), 270 * 16, 180 * 16)
    p.drawArc(QRectF(7.6, 8.8, 7.4, 6.4), 0 * 16, 90 * 16)


def _draw_win_min(p: QPainter) -> None:
    """标题栏「最小化」：一根横杠。"""
    p.drawLine(QPointF(3.4, 8.0), QPointF(12.6, 8.0))


def _draw_win_max(p: QPainter) -> None:
    """标题栏「最大化」：空心方块。"""
    p.drawRect(QRectF(3.4, 3.4, 9.2, 9.2))


def _draw_win_restore(p: QPainter) -> None:
    """标题栏「还原」：两个错开的方块。"""
    p.drawRect(QRectF(5.4, 2.6, 8.0, 8.0))
    _poly(p, [(2.6, 5.4), (2.6, 13.4), (10.6, 13.4), (10.6, 11.4)])


def _draw_win_fold(p: QPainter) -> None:
    """标题栏「收起侧栏」：方框里一个向下的三角（照原版那颗按钮）。"""
    p.drawRect(QRectF(2.6, 3.4, 10.8, 9.2))
    p.setBrush(p.pen().color())
    _poly(p, [(5.6, 6.8), (10.4, 6.8), (8.0, 9.6)], close=True)
    p.setBrush(Qt.NoBrush)


def _draw_lock(p: QPainter) -> None:
    """闭锁（原版编辑栏最右那颗）。"""
    p.drawRect(QRectF(3.4, 7.0, 9.2, 7.0))
    p.drawArc(QRectF(5.0, 1.8, 6.0, 7.4), 0 * 16, 180 * 16)


def _draw_unlock(p: QPainter) -> None:
    """开锁：锁梁向右偏出去。"""
    p.drawRect(QRectF(3.4, 7.0, 9.2, 7.0))
    p.drawArc(QRectF(7.0, 1.8, 6.0, 7.4), 0 * 16, 180 * 16)
    p.drawLine(QPointF(7.0, 5.5), QPointF(7.0, 7.0))


def _draw_pen(p: QPainter) -> None:
    """画笔（原版编辑栏里那颗铅笔）。"""
    _poly(p, [(2.6, 13.4), (3.6, 9.8), (11.2, 2.2), (13.8, 4.8), (6.2, 12.4)],
          close=True)
    p.drawLine(QPointF(10.0, 3.4), QPointF(12.6, 6.0))


def _draw_paste(p: QPainter) -> None:
    """剪贴板（原版编辑栏里的「粘贴」）。"""
    p.drawRect(QRectF(3.0, 3.4, 10.0, 11.2))
    p.drawRect(QRectF(5.6, 1.8, 4.8, 3.0))
    p.drawLine(QPointF(5.4, 8.0), QPointF(10.6, 8.0))
    p.drawLine(QPointF(5.4, 11.0), QPointF(10.6, 11.0))


def _draw_wrench(p: QPainter) -> None:
    """扳手 —— 主界面底排「设置」那颗（用户 2026-11-23：``设置的图标改成扳手图标``）。

    16×16 画布：一根 45° 斜手柄 + 右上角**开口梅花头**（``drawArc`` 留 75° 缺口
    当开口），手柄末端补一小段圆头当握把。22px 下仍能一眼看出是扳手 ——
    齿轮（旧图标）在这个尺寸会和"太阳"糊在一起。
    """
    base = p.pen()
    pen = QPen(base.color())
    # ★ 图标是 16×16 画布再缩放到 22px：线宽 2.2 缩下去约 3px，太细会断成虚线
    pen.setWidthF(2.2)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)
    p.drawLine(QPointF(4.0, 11.9), QPointF(9.3, 6.6))
    radius = 3.1
    p.drawArc(
        QRectF(11.1 - radius, 4.9 - radius, radius * 2, radius * 2),
        30 * 16, 285 * 16,
    )
    p.setPen(base)


def _draw_settings(p: QPainter) -> None:
    """齿轮（设置）—— 16×16 画布：中心圆 + 8 根辐条。"""
    import math

    p.drawEllipse(QRectF(5.4, 5.4, 5.2, 5.2))
    for angle in range(0, 360, 45):
        rad = math.radians(angle)
        x1 = 8.0 + 4.4 * math.cos(rad)
        y1 = 8.0 + 4.4 * math.sin(rad)
        x2 = 8.0 + 6.4 * math.cos(rad)
        y2 = 8.0 + 6.4 * math.sin(rad)
        p.drawLine(QPointF(x1, y1), QPointF(x2, y2))


def _draw_recent(p: QPainter) -> None:
    """气泡 + 小时钟 —— 原版图标行第 3 颗「最近联系人」（§2.18 实测）。"""
    p.drawRoundedRect(QRectF(1.2, 1.6, 10.6, 7.8), 2.2, 2.2)
    _poly(p, [(3.2, 9.0), (3.2, 11.4), (5.4, 9.0)], close=True)
    p.drawEllipse(QRectF(8.2, 7.4, 6.6, 6.6))
    p.drawLine(QPointF(11.5, 8.8), QPointF(11.5, 10.7))
    p.drawLine(QPointF(11.5, 10.7), QPointF(13.0, 11.3))


def _draw_calendar(p: QPainter) -> None:
    """日历 —— 原版底排第 1 颗（停靠「日历/提醒」面板，§2.18 实测）。"""
    p.drawRoundedRect(QRectF(1.8, 3.2, 12.4, 11.0), 1.6, 1.6)
    p.drawLine(QPointF(1.8, 6.6), QPointF(14.2, 6.6))
    p.drawLine(QPointF(5.0, 1.6), QPointF(5.0, 4.2))
    p.drawLine(QPointF(11.0, 1.6), QPointF(11.0, 4.2))


def _draw_log(p: QPainter) -> None:
    """文档 + 小时钟 —— 原版底排第 2 行第 4 颗「查看聊天记录」（§2.18 实测）。"""
    p.drawRoundedRect(QRectF(2.2, 1.4, 8.8, 13.2), 1.4, 1.4)
    for y in (4.4, 6.6, 8.8):
        p.drawLine(QPointF(4.2, y), QPointF(9.0, y))
    p.drawEllipse(QRectF(8.4, 8.4, 6.4, 6.4))
    p.drawLine(QPointF(11.6, 9.8), QPointF(11.6, 11.6))
    p.drawLine(QPointF(11.6, 11.6), QPointF(13.1, 12.2))


def _draw_apps(p: QPainter) -> None:
    """2×2 彩色小方块 —— 原版底排第 1 行第 5 颗「飞秋应用管理器」（§2.18 实测）。"""
    for x in (2.0, 8.8):
        for y in (2.0, 8.8):
            p.drawRoundedRect(QRectF(x, y, 5.2, 5.2), 1.3, 1.3)


def _draw_shirt(p: QPainter) -> None:
    """T 恤 —— 原版标题栏第 2 颗「更换皮肤」（§2.18 实测）。"""
    _poly(p, [(5.8, 2.0), (3.0, 3.4), (1.2, 6.6), (3.8, 8.0), (4.6, 6.8),
              (4.6, 13.6), (11.4, 13.6), (11.4, 6.8), (12.2, 8.0), (14.8, 6.6),
              (13.0, 3.4), (10.2, 2.0), (8.0, 4.0)], close=True)


_DRAWERS: dict[str, Callable[[QPainter], None]] = {
    "smiley": _draw_smiley,
    "font": _draw_font,
    "palette": _draw_palette,
    "face": _draw_face,
    "file": _draw_file,
    "folder": _draw_folder,
    "share": _draw_share,
    "screenshot": _draw_screenshot,
    "scissors": _draw_scissors,
    "caret-down": _draw_caret_down,
    "knock": _draw_knock,
    "clock": _draw_clock,
    "eraser": _draw_eraser,
    "save": _draw_save,
    "image": _draw_image,
    "transfer": _draw_transfer,
    "clip": _draw_clip,
    "chevron-left": _draw_chevron_left,
    "chevron-right": _draw_chevron_right,
    "group-down": _draw_group_down,
    "group-right": _draw_group_right,
    "search": _draw_search,
    "settings": _draw_settings,
    "wrench": _draw_wrench,
    "check": _draw_check,
    "menu": _draw_menu,
    "refresh": _draw_refresh,
    "message": _draw_message,
    "chat-group": _draw_chat_group,
    "globe": _draw_globe,
    "recent": _draw_recent,
    "calendar": _draw_calendar,
    "log": _draw_log,
    "apps": _draw_apps,
    "shirt": _draw_shirt,
    "help": _draw_help,
    "close": _draw_close,
    "bulb": _draw_bulb,
    "person": _draw_person,
    "users": _draw_users,
    "win-min": _draw_win_min,
    "win-max": _draw_win_max,
    "win-restore": _draw_win_restore,
    "win-fold": _draw_win_fold,
    "lock": _draw_lock,
    "unlock": _draw_unlock,
    "pen": _draw_pen,
    "paste": _draw_paste,
}


def available() -> list[str]:
    """所有可用的图标名（供测试遍历，防止画法函数漏注册）。"""
    return sorted(_DRAWERS)


def pixmap(name: str, color, size: int = 16, ratio: float = 1.0) -> QPixmap:
    """画一张 ``size x size`` 的图标位图。未知名字返回空 pixmap。

    §2.34：画完**统一重着色** —— 三十来个绘制函数内部各自 ``setPen`` 固定色
    （默认黑笔画），换到深色皮肤后黑图标在深底上根本看不见。这里保留 alpha、
    把 RGB 全部换成目标 ``color``（单色图标重映射），任何皮肤下对比度都成立。
    """
    drawer = _DRAWERS.get(name)
    px = QPixmap(max(1, int(size * ratio)), max(1, int(size * ratio)))
    px.setDevicePixelRatio(ratio)
    px.fill(Qt.transparent)
    if drawer is None:
        return px

    painter = QPainter(px)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setRenderHint(QPainter.TextAntialiasing, True)
    try:
        painter.scale(ratio * size / CANVAS, ratio * size / CANVAS)
        painter.setPen(_pen(QColor(color)))
        painter.setBrush(Qt.NoBrush)
        drawer(painter)
    finally:
        painter.end()
    return _retint(px, color)


def _retint(px: QPixmap, color) -> QPixmap:
    """把图标重映射成 ``color``，**保留高光区**（§2.34）。

    简单的"整张单色化"会毁掉双色图标：分组圆盘是"绿盘 + 白三角"，
    整体染成一色后三角消失，展开/折叠两个图标看起来一模一样（踩过，
    被 `test_tree_icons_follow_expand_state` 当场抓住）。所以规则是：
    亮度 ≥ 215 的像素（白色高光/描边）保持白色，其余换成目标色。
    """
    target = QColor(color)
    if not target.isValid():
        return px
    img = px.toImage().convertToFormat(QImage.Format_ARGB32)
    red, green, blue = target.red(), target.green(), target.blue()
    for y in range(img.height()):
        for x in range(img.width()):
            pixel = img.pixel(x, y)
            alpha = (pixel >> 24) & 0xFF
            if not alpha:
                continue
            r, g, b = (pixel >> 16) & 0xFF, (pixel >> 8) & 0xFF, pixel & 0xFF
            if 0.299 * r + 0.587 * g + 0.114 * b >= 215:
                r = g = b = 255
            else:
                r, g, b = red, green, blue
            img.setPixel(x, y, (alpha << 24) | (r << 16) | (g << 8) | b)
    return QPixmap.fromImage(img)


def icon(
    name: str,
    color,
    *,
    size: int = 16,
    hover_color: Optional[str] = None,
) -> QIcon:
    """取一个图标。``hover_color`` 给了就额外生成一个 hover 态位图。

    没有 QApplication 的裸环境下（比如纯逻辑测试）返回空 :class:`QIcon`，
    不抛异常 —— 图标只是装饰，不该让界面装配挂掉。
    """
    result = QIcon()
    if QApplication.instance() is None:
        return result

    ratio = _device_ratio()
    result.addPixmap(pixmap(name, color, size, ratio), QIcon.Normal, QIcon.Off)
    result.addPixmap(
        pixmap(name, hover_color or color, size, ratio), QIcon.Active, QIcon.Off
    )
    # 禁用态用同一个位图，交给 QSS/透明度处理，避免出现"消失的按钮"
    result.addPixmap(pixmap(name, color, size, ratio), QIcon.Disabled, QIcon.Off)
    return result


def _device_ratio() -> float:
    app = QApplication.instance()
    if app is None:
        return 1.0
    screen = app.primaryScreen()
    if screen is None:
        return 1.0
    return float(screen.devicePixelRatio() or 1.0)


# ---------------------------------------------------------------------------
# 原版位图资源（§2.18）
#
# `linx/assets/orig/*.png` 是从**本机原版飞秋的 1:1 截图**里逐像素抠出来的
# 图标位图（工具 `tools/extract_icons.py`）。原版的图标是彩色位图，
# 自绘的单色线稿怎么调都不像，所以主界面骨架上的图标一律优先用位图。
#
# 尺寸**不缩放**：抠出来就是原尺寸（20~25px），套用时按原始尺寸落位。
# 找不到资源时返回 None，由调用方回退到自绘图标 —— 资源缺失不该让界面挂掉。
# ---------------------------------------------------------------------------

_ASSET_CACHE: dict[str, Optional[QPixmap]] = {}
_ASSET_DIR: Optional[str] = None
_ASSET_PROBED = False


def asset_dir() -> Optional[str]:
    """位图资源目录；兼容 PyInstaller 打包后的 ``sys._MEIPASS``。"""
    global _ASSET_DIR, _ASSET_PROBED
    if not _ASSET_PROBED:
        _ASSET_PROBED = True
        candidates = []
        base = getattr(sys, "_MEIPASS", None)
        if base:
            candidates.append(os.path.join(base, "linx", "assets", "orig"))
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        candidates.append(os.path.join(here, "assets", "orig"))
        for path in candidates:
            if os.path.isdir(path):
                _ASSET_DIR = path
                break
    return _ASSET_DIR


# ---------------------------------------------------------------------------
# 用户提供的**全彩**小图（§2.178）
#
# 原版位图资源已按版权要求清空（§2.34），但用户自己给的图（比如"窗口抖动"
# 那个表情）是例外：那是用户提供的素材，不是从原版程序里抠的。
# 这类图有渐变和多种颜色，**不能走 `_retint` 单色重映射**（会被染成一坨），
# 所以单独开一条读取通道，颜色原样保留。
# ---------------------------------------------------------------------------

_USER_ICON_DIR: Optional[str] = None
_USER_ICON_PROBED = False


def user_icon_dir() -> Optional[str]:
    """``linx/assets/icons``：用户给的全彩小图目录（兼容 ``sys._MEIPASS``）。"""
    global _USER_ICON_DIR, _USER_ICON_PROBED
    if not _USER_ICON_PROBED:
        _USER_ICON_PROBED = True
        candidates = []
        base = getattr(sys, "_MEIPASS", None)
        if base:
            candidates.append(os.path.join(base, "linx", "assets", "icons"))
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        candidates.append(os.path.join(here, "assets", "icons"))
        for path in candidates:
            if os.path.isdir(path):
                _USER_ICON_DIR = path
                break
    return _USER_ICON_DIR


def user_bitmap(name: str) -> Optional[QPixmap]:
    """取用户给的全彩位图；没有资源返回 None（调用方回退自绘图标）。

    ★ 缓存 key 加 ``user:`` 前缀：和 :func:`bitmap` 共用 ``_ASSET_CACHE``，
    不加前缀的话同名资源会互相串（一块单色、一块全彩）。
    """
    key = "user:" + name
    if key in _ASSET_CACHE:
        return _ASSET_CACHE[key]
    if QApplication.instance() is None:
        return None
    directory = user_icon_dir()
    if not directory:
        return None
    path = os.path.join(directory, name + ".png")
    if not os.path.isfile(path):
        return None
    image = QImage(path)
    if image.isNull():
        return None
    px = QPixmap.fromImage(image)
    px.setDevicePixelRatio(1.0)
    _ASSET_CACHE[key] = px
    return px


def asset_names() -> list[str]:
    """可用的位图资源名（供测试遍历）。"""
    directory = asset_dir()
    if not directory:
        return []
    return sorted(
        f[:-4] for f in os.listdir(directory)
        if f.endswith(".png") and f != "manifest.json"
    )


def bitmap(name: str) -> Optional[QPixmap]:
    """取原版抠出来的位图（**原始尺寸，不缩放**）。没有该资源返回 None。"""
    if name in _ASSET_CACHE:
        return _ASSET_CACHE[name]
    if QApplication.instance() is None:
        return None
    directory = asset_dir()
    if not directory:
        return None
    path = os.path.join(directory, name + ".png")
    if not os.path.isfile(path):
        return None
    image = QImage(path)
    if image.isNull():
        return None
    px = QPixmap.fromImage(image)
    px.setDevicePixelRatio(1.0)
    _ASSET_CACHE[name] = px
    return px


def bitmap_icon(name: str) -> QIcon:
    """把位图包成 :class:`QIcon`；没有该资源时返回空 QIcon（不抛异常）。"""
    result = QIcon()
    px = bitmap(name)
    if px is not None:
        result.addPixmap(px)
    return result


def bitmap_size(name: str) -> Optional[tuple[int, int]]:
    px = bitmap(name)
    return None if px is None else (px.width(), px.height())


def has_bitmap(name: str) -> bool:
    return bitmap(name) is not None


# ---------------------------------------------------------------------------
# 彩色图标（群聊窗顶部工具条 / 格式条 / 成员行，§2.93）
#
# 上面那套自绘是**单色线稿**：``pixmap()`` 会 ``_retint`` 成当前文字色。
# 原版群聊窗的工具条却是彩色位图，单色线稿怎么调都不像。这里另画一组彩色
# 图元 —— 只借"配色 + 形状语义"（文档/纸/文件夹/星星/小人/锁），**不复制
# 原版素材**（用户明确要求不保留原版 UI 素材）。所以这组**不做 retint**。
#
# 画法仍约定在 16x16 逻辑坐标系里，由 color_icon() 缩放到目标尺寸。
# ---------------------------------------------------------------------------

def _cq(color: str) -> QColor:
    return QColor(color)


def _cpen(p: QPainter, color: str, width: float = 1.0) -> None:
    pen = QPen(_cq(color))
    pen.setWidthF(width)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)


def _crect(p: QPainter, x: float, y: float, w: float, h: float) -> None:
    p.drawRect(QRectF(x, y, w, h))


def _cdoc(p: QPainter) -> None:
    """蓝色文档 + 绿色加号（修改群资料）。"""
    _cpen(p, "#2f6fb0", 0.9)
    p.setBrush(_cq("#f6fbff"))
    _crect(p, 1.6, 1.2, 9.4, 12.6)
    _cpen(p, "#9fc0df", 0.7)
    for y in (4.2, 6.6, 9.0):
        p.drawLine(QPointF(3.2, y), QPointF(9.6, y))
    p.setPen(Qt.NoPen)
    p.setBrush(_cq("#2ca44b"))
    _crect(p, 8.6, 8.6, 6.6, 6.6)
    p.setBrush(_cq("#ffffff"))
    _crect(p, 11.2, 10.9, 1.4, 4.2)
    _crect(p, 9.8, 12.3, 4.2, 1.4)


def _cpaper_arrow(p: QPainter) -> None:
    """白纸 + 绿色右箭头（给群成员发送文件）。"""
    _cpen(p, "#5b7a99", 0.9)
    p.setBrush(_cq("#ffffff"))
    _crect(p, 1.4, 1.6, 10.2, 12.8)
    _cpen(p, "#b9cbdd", 0.7)
    for y in (4.4, 6.8, 9.2):
        p.drawLine(QPointF(3.0, y), QPointF(9.4, y))
    p.setPen(Qt.NoPen)
    p.setBrush(_cq("#2ca44b"))
    _poly(p, [(7.2, 9.0), (11.6, 9.0), (11.6, 7.4),
              (15.0, 10.6), (11.6, 13.8), (11.6, 12.2),
              (7.2, 12.2)], close=True)


def _cfolder(p: QPainter) -> None:
    """棕色文件夹（群共享文件）。"""
    p.setPen(Qt.NoPen)
    p.setBrush(_cq("#a9712f"))
    _crect(p, 1.2, 5.0, 13.6, 9.4)
    p.setBrush(_cq("#d9a35a"))
    _poly(p, [(1.4, 5.0), (5.8, 5.0), (7.2, 3.0), (1.4, 3.0)], close=True)
    p.setBrush(_cq("#f0c282"))
    _poly(p, [(1.4, 6.2), (14.6, 6.2), (13.2, 14.2), (2.8, 14.2)], close=True)


def _cmembers(p: QPainter) -> None:
    """蓝衣小人 + 黄色星星（管理群成员）。"""
    p.setPen(Qt.NoPen)
    p.setBrush(_cq("#3f7fc1"))
    p.drawEllipse(QPointF(6.0, 4.4), 2.6, 2.6)
    _poly(p, [(2.2, 13.4), (3.0, 8.0), (9.0, 8.0), (9.8, 13.4)], close=True)
    p.setBrush(_cq("#f2c018"))
    _poly(p, [(11.8, 2.0), (13.0, 5.0), (16.0, 5.2), (13.7, 7.2),
              (14.5, 10.2), (11.8, 8.4), (9.1, 10.2), (9.9, 7.2),
              (7.6, 5.2), (10.6, 5.0)], close=True)


def _cmonitor(p: QPainter) -> None:
    p.setPen(Qt.NoPen)
    p.setBrush(_cq("#3d7fc4"))
    _crect(p, 1.4, 2.2, 13.2, 9.0)
    p.setBrush(_cq("#d8ecff"))
    _crect(p, 2.6, 3.4, 10.8, 6.6)
    p.setBrush(_cq("#55708c"))
    _crect(p, 6.6, 11.2, 2.8, 2.0)
    _crect(p, 4.2, 13.2, 7.6, 1.2)


def _cimage(p: QPainter) -> None:
    p.setPen(Qt.NoPen)
    p.setBrush(_cq("#8ecdf3"))
    _crect(p, 1.4, 2.4, 13.2, 11.2)
    p.setBrush(_cq("#f6d36a"))
    p.drawEllipse(QPointF(11.4, 5.2), 1.8, 1.8)
    p.setBrush(_cq("#4f9c53"))
    _poly(p, [(1.4, 13.6), (5.4, 8.0), (8.4, 11.0),
              (11.0, 7.6), (14.6, 13.6)], close=True)


def _cpencil(p: QPainter) -> None:
    p.setPen(Qt.NoPen)
    p.setBrush(_cq("#f0a52a"))
    _poly(p, [(3.0, 12.4), (11.8, 2.8), (13.6, 4.6), (4.8, 14.2),
              (2.4, 14.6)], close=True)
    p.setBrush(_cq("#4a4a4a"))
    _poly(p, [(2.4, 14.6), (3.0, 12.4), (4.8, 14.2)], close=True)


def _cnote(p: QPainter) -> None:
    p.setPen(Qt.NoPen)
    p.setBrush(_cq("#f7d774"))
    _crect(p, 2.2, 2.0, 11.6, 12.0)
    p.setBrush(_cq("#d8ab3c"))
    _crect(p, 2.2, 2.0, 11.6, 2.4)
    _cpen(p, "#a8812c", 0.8)
    for y in (7.0, 9.4, 11.8):
        p.drawLine(QPointF(4.2, y), QPointF(11.6, y))


def _chand(p: QPainter) -> None:
    p.setPen(Qt.NoPen)
    p.setBrush(_cq("#f3c9a0"))
    _poly(p, [(4.0, 14.0), (2.6, 8.4), (4.2, 7.8), (5.6, 9.6),
              (5.6, 2.6), (7.6, 2.6), (7.6, 9.0), (8.8, 3.4),
              (10.6, 3.6), (10.6, 9.2), (11.8, 5.0), (13.6, 5.6),
              (13.2, 11.4), (12.2, 14.0)], close=True)


def _cface(p: QPainter) -> None:
    p.setPen(Qt.NoPen)
    p.setBrush(_cq("#e25b4c"))
    p.drawEllipse(QPointF(8.0, 8.0), 6.4, 6.4)
    p.setBrush(_cq("#ffffff"))
    p.drawEllipse(QPointF(5.8, 6.4), 1.2, 1.2)
    p.drawEllipse(QPointF(10.2, 6.4), 1.2, 1.2)
    _cpen(p, "#ffffff", 0.9)
    p.drawArc(QRectF(5.4, 8.4, 5.2, 3.6), 200 * 16, 140 * 16)


def _crobot(p: QPainter) -> None:
    p.setPen(Qt.NoPen)
    p.setBrush(_cq("#b8c6d4"))
    _crect(p, 3.0, 4.0, 10.0, 8.6)
    p.setBrush(_cq("#ffffff"))
    _crect(p, 4.4, 6.2, 2.2, 2.2)
    _crect(p, 9.4, 6.2, 2.2, 2.2)
    p.setBrush(_cq("#6f8ba5"))
    _crect(p, 6.8, 1.0, 2.4, 2.6)
    p.drawEllipse(QPointF(8.0, 1.0), 1.2, 1.2)


def _clock_green(p: QPainter) -> None:
    p.setPen(Qt.NoPen)
    p.setBrush(_cq("#3aa35a"))
    _crect(p, 4.0, 7.0, 8.0, 7.4)
    _cpen(p, "#2d8a4a", 1.6)
    p.setBrush(Qt.NoBrush)
    p.drawArc(QRectF(5.2, 2.2, 5.6, 6.4), 0, 180 * 16)
    p.setBrush(_cq("#ffffff"))
    _crect(p, 7.2, 9.4, 1.6, 3.0)


def _cmember(p: QPainter) -> None:
    """成员行左边那颗黄色小人（原版每行一颗）。"""
    p.setPen(Qt.NoPen)
    p.setBrush(_cq("#f0b429"))
    p.drawEllipse(QPointF(8.0, 4.2), 2.8, 2.8)
    p.setBrush(_cq("#4a86c8"))
    _poly(p, [(3.6, 14.0), (4.6, 8.0), (11.4, 8.0), (12.4, 14.0)], close=True)


_COLOR_DRAWERS: dict[str, Callable[[QPainter], None]] = {
    "group-profile": _cdoc,
    "group-sendfile": _cpaper_arrow,
    "group-folder": _cfolder,
    "group-members": _cmembers,
    "fmt-monitor": _cmonitor,
    "fmt-image": _cimage,
    "fmt-pen": _cpencil,
    "fmt-note": _cnote,
    "fmt-hand": _chand,
    "fmt-face": _cface,
    "fmt-robot": _crobot,
    "fmt-lock": _clock_green,
    "member": _cmember,
}


def color_icon(name: str, size: int = 24) -> QIcon:
    """取一颗彩色图标；没有 QApplication / 未知名字时返回空 QIcon。"""
    result = QIcon()
    if QApplication.instance() is None:
        return result
    drawer = _COLOR_DRAWERS.get(name)
    if drawer is None:
        return result
    ratio = _device_ratio()
    px = QPixmap(max(1, int(size * ratio)), max(1, int(size * ratio)))
    px.setDevicePixelRatio(ratio)
    px.fill(Qt.transparent)
    painter = QPainter(px)
    painter.setRenderHint(QPainter.Antialiasing, True)
    try:
        painter.scale(ratio * size / CANVAS, ratio * size / CANVAS)
        painter.setPen(Qt.NoPen)
        painter.setBrush(Qt.NoBrush)
        drawer(painter)
    finally:
        painter.end()
    result.addPixmap(px)
    return result
