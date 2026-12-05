"""皮肤包：**皮肤颜色 + 自定义树型控件 + 透明度**，一个文件带走。

官网 2013 版新增功能的原文（id7）：

    可以把**皮肤颜色，自定义树型控件，透明度**做成皮肤包导入导出

原版的皮肤包是**位图包**：``.frs``（正式）/ ``.frt``（测试），本质是一个 zip，
里面是 ``common.xml`` + 一堆图片 —— 字符串表里的
``不是飞秋皮肤包文件(*.frs)``、``解压飞秋皮肤包``、``打包成飞秋皮肤测试包``、
``已复制至飞秋皮肤目录:`` 都是这条链路。

复写版整套 UI 是 QSS 生成的，**没有位图皮肤**，所以皮肤包换成一份 JSON
（``.fsp``），内容正好对应原版那句话里的三样东西：配色表、好友树度量、透明度。

为什么要"包"而不是"直接改设置"：皮肤包是**可分享的** —— 调好一套发给同事，
对方导入就是同一套外观。这才是"导入导出"真正的价值，也是这个模块存在的理由。

设计上的两条硬要求：

* **坏包不能打断启动**。用户能手改这些文件，一个手改坏掉的包只跳过它自己。
* **颜色值必须逐个校验**。``QColor('')`` 是合法的"无效色"，直接塞进 QSS 会
  让整条样式失效（症状是"某一块突然变成系统灰"），比不导入更难查。
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import fields, replace
from typing import Optional

from PySide6.QtGui import QColor

from . import theme
from .theme import Palette
from ..i18n import tr

#: 皮肤包格式标记 —— 导入时必须一字不差，这是"是不是我们的包"的唯一判据
PACKAGE_FORMAT = "linx-skin"
PACKAGE_VERSION = 1

SKIN_EXT = ".fsp"
SKIN_FILTER = "皮肤包 (*.fsp)"

#: 透明度下限与主窗 ``setWindowOpacity`` 的夹取保持一致（太淡就没法用了）
OPACITY_MIN = 0.4
OPACITY_MAX = 1.0

#: 皮肤包里可以覆盖的配色字段。
#:
#: 从 :class:`Palette` 的字段表里**自动取**，而不是手写一份清单 —— 手写的
#: 那份一定会随着调色板加字段而漏掉（漏掉的表现是"导出再导入丢了一种颜色"，
#: 极难发现）。``key`` / ``label`` 是身份不是颜色，排除掉。
#: §2.111：``chrome`` 也排除 —— 它是字符串，但取值是 ``modern``/``classic``
#: 这种**枚举**，塞进"颜色校验"那一关会被判非法并静默丢弃（表现是"导出的
#: 原版格局皮肤，别人导入后变成圆角"）。它走单独的 :func:`_chrome_from`。
_NOT_COLOR = ("key", "label", "chrome")
COLOR_FIELDS: tuple[str, ...] = tuple(
    f.name
    for f in fields(Palette)
    if str(f.type) in ("str", "<class 'str'>") and f.name not in _NOT_COLOR
)

#: 树型控件可覆盖的度量及其合法区间（防止手改出一个 300px 的行高）
TREE_LIMITS: dict[str, tuple[int, int]] = {
    "group_row": (12, 60),
    "peer_row": (16, 90),
    "indent": (0, 60),
}


class SkinPackageError(ValueError):
    """皮肤包不合法。``str(exc)`` 就是给用户看的那句话（口径照抄原版）。"""


#: 本次启动从皮肤目录读到的包内容（``key -> raw``）。
#: 树度量不落 settings，靠它跟着皮肤包走（见 :func:`tree_metrics_for`）。
_LOADED: dict[str, dict] = {}


# --------------------------------------------------------------------------
# 校验
# --------------------------------------------------------------------------


def valid_color(value: object) -> bool:
    """这个值能不能当颜色用。**空串不算** —— 校验它会静默毁掉整条样式。"""
    if not isinstance(value, str) or not value.strip():
        return False
    return QColor(value).isValid()


def clamp_opacity(value: object) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return OPACITY_MAX
    if number != number:  # NaN
        return OPACITY_MAX
    return max(OPACITY_MIN, min(OPACITY_MAX, number))


def clamp_tree_value(name: str, value: object) -> Optional[int]:
    """夹进合法区间；不是整数就返回 ``None``（表示"这项不改"）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return None
    low, high = TREE_LIMITS[name]
    return max(low, min(high, number))


# --------------------------------------------------------------------------
# 读 / 写
# --------------------------------------------------------------------------


def read_skin(path: str) -> dict:
    """读一个皮肤包并做**结构校验**。不合法一律抛 :class:`SkinPackageError`。

    错误文案照原版：``不是<原产品名>皮肤包文件(*.frs)`` —— 本产品改过名，
    所以只保留句式（"不是皮肤包文件"），不再带旧品牌字样。
    """
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except OSError as exc:
        raise SkinPackageError(
            tr('皮肤包加载出错！皮肤将采用系统默认皮肤包。\n{0}').format(exc)
        ) from exc
    except ValueError as exc:
        raise SkinPackageError("不是皮肤包文件(*.fsp)") from exc
    if not isinstance(raw, dict) or raw.get("format") != PACKAGE_FORMAT:
        raise SkinPackageError("不是皮肤包文件(*.fsp)")
    return raw


def export_skin(
    path: str,
    palette: Palette,
    *,
    name: str = "",
    tree: Optional[dict] = None,
    opacity: Optional[float] = None,
) -> dict:
    """把一套配色（+ 树度量 + 透明度）写成皮肤包，返回写出去的内容。"""
    payload: dict = {
        "format": PACKAGE_FORMAT,
        "version": PACKAGE_VERSION,
        "name": (name or palette.label or palette.key),
        # 记下"从哪套内置皮肤改的"—— 导入方只要认这套 base 就能拿到全部回退色，
        # 不必要求包里有全部字段（手写的皮肤包通常只改几个颜色）。
        "base": palette.key,
        "colors": {field: getattr(palette, field) for field in COLOR_FIELDS},
        # §2.111：格局与圆角不是颜色，单独存 —— 不存的话"原版格局"这套皮肤
        # 导出再导入会变成圆角的 modern（用户会以为"皮肤包坏了"）。
        "chrome": palette.chrome,
        "radius": int(palette.radius),
        "tree": {key: theme.tree_metric(key) for key in TREE_LIMITS},
    }
    if opacity is not None:
        payload["opacity"] = clamp_opacity(opacity)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    return payload


# --------------------------------------------------------------------------
# 从包内容构造出可用的东西
# --------------------------------------------------------------------------


def package_label(raw: dict, fallback: str = "") -> str:
    name = raw.get("name")
    return name.strip() if isinstance(name, str) and name.strip() else fallback


def _chrome_from(raw: dict, base: Palette) -> tuple[str, int]:
    """包里的格局与圆角（缺项 / 非法项一律回落到 base 皮肤的值）。

    §2.111：``chrome`` 只认两个值，别的一律当 ``modern`` —— 这个字段直接决定
    QSS 分支，认错一个值就会让整套界面走错风格，比"没读到"更糟。
    """
    chrome = raw.get("chrome")
    if chrome not in ("modern", "classic"):
        chrome = base.chrome
    try:
        radius = int(raw.get("radius", base.radius))
    except (TypeError, ValueError):
        radius = base.radius
    return chrome, max(0, min(12, radius))


def palette_from_package(raw: dict, key: str, label: str = "") -> Palette:
    """按包内容生成一套调色板：**内置 base 皮肤 + 包里覆盖的颜色**。

    base 认不出来时退回默认皮肤 —— 别人用新版本导出的包，在旧版本里
    至少还能用成"默认皮肤 + 能认的颜色"，而不是直接报错拒绝。
    """
    base = theme.get_palette(str(raw.get("base") or ""))
    overrides: dict[str, str] = {}
    colors = raw.get("colors")
    if isinstance(colors, dict):
        for field in COLOR_FIELDS:
            value = colors.get(field)
            if valid_color(value):
                overrides[field] = value
    title = package_label(raw, label) or key
    chrome, radius = _chrome_from(raw, base)
    return replace(
        base, key=key, label=title, chrome=chrome, radius=radius, **overrides
    )


def tree_from_package(raw: dict) -> dict[str, int]:
    """包里的树度量（缺项 / 非法项回落到原版实测值）。"""
    out = {key: theme.tree_metric(key) for key in TREE_LIMITS}
    tree = raw.get("tree")
    if isinstance(tree, dict):
        for name in TREE_LIMITS:
            value = clamp_tree_value(name, tree.get(name))
            if value is not None:
                out[name] = value
    return out


def opacity_from_package(raw: dict) -> float:
    if "opacity" not in raw:
        return OPACITY_MAX
    return clamp_opacity(raw.get("opacity"))


# --------------------------------------------------------------------------
# 用户皮肤目录
# --------------------------------------------------------------------------


def user_skin_dir() -> str:
    """``<数据目录>/skins`` —— 导入过的皮肤包躺在这里，下次启动自动注册。"""
    from ..store.config import data_dir

    path = os.path.join(data_dir(), "skins")
    os.makedirs(path, exist_ok=True)
    return path


def skin_key(path: str) -> str:
    """由文件名生成皮肤 key。

    加 ``user:`` 前缀是为了**绝不会和内置皮肤撞车** —— 否则一个叫
    ``linx.fsp`` 的包会把默认皮肤顶掉，而默认皮肤是用户唯一的退路。
    """
    return "user:" + os.path.splitext(os.path.basename(path))[0]


def register_package(raw: dict, key: str, label: str = "") -> Palette:
    """把包内容注册进 :data:`theme.SKINS`，返回生成的那套调色板。"""
    palette = palette_from_package(raw, key, label)
    theme.SKINS[key] = palette
    _LOADED[key] = raw
    return palette


def install_skin(path: str) -> tuple[str, dict]:
    """校验 → 复制进皮肤目录 → 注册。返回 ``(复制后的路径, 包内容)``。

    **先校验再复制**：让用户挑一个不是皮肤包的文件时不留下垃圾。
    """
    raw = read_skin(path)
    folder = user_skin_dir()
    target = os.path.join(folder, os.path.basename(path))
    if os.path.normcase(os.path.abspath(target)) != os.path.normcase(os.path.abspath(path)):
        shutil.copy2(path, target)
    register_package(raw, skin_key(target))
    return target, raw


def load_user_skins() -> int:
    """启动时把皮肤目录里的包全部注册进来，返回注册成功的数量。

    ⚠️ **坏包只跳过，绝不抛出** —— 一个手改坏的皮肤包不该让程序起不来。
    """
    _LOADED.clear()
    count = 0
    try:
        names = sorted(os.listdir(user_skin_dir()))
    except OSError:
        return 0
    for name in names:
        if os.path.splitext(name)[1].lower() != SKIN_EXT:
            continue
        path = os.path.join(user_skin_dir(), name)
        try:
            raw = read_skin(path)
        except SkinPackageError:
            continue
        register_package(raw, skin_key(path))
        count += 1
    return count


def tree_metrics_for(key: str) -> Optional[dict]:
    """某个皮肤包带的树度量；``None`` = 没这个包（调用方应恢复默认值）。

    为什么要在这里查：树度量**不写进 settings**，它跟着皮肤包走。重启后
    ``load_user_skins()`` 重新读一遍包，这里就能把度量还原回来 ——
    否则用户导入一套改过行高的皮肤，下次启动就只剩配色对、行高跑回原版了。
    """
    raw = _LOADED.get(key)
    return tree_from_package(raw) if raw else None
