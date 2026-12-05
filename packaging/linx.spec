# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置。

不要直接跑这个文件，用 ``python packaging/build.py``：它会先生成图标与版本信息，
再通过环境变量把选项传进来。

为什么用环境变量而不是命令行开关：**PyInstaller 在传入 .spec 时会忽略
``--onefile`` / ``--windowed`` 这类开关**（它只会静静地在日志里提一句
"options ignored"），所以"用命令行开关覆盖 spec"这条路是走不通的。
环境变量在这里是唯一可靠且不重复维护 spec 的方式。

支持的环境变量：
  LINX_ONEFILE=1    打成单文件（默认目录版）
  LINX_WINDOWED=1   不显示控制台窗口

几个刻意的取舍：

* **默认打成目录（onedir）而不是单文件**。Qt 应用打成单文件后每次启动都要把
  ~80MB 的 Qt 库解压到临时目录，冷启动常常 3~5 秒，杀软还会反复扫描。
  目录版启动接近原生速度，代价是一个文件夹。

* **排除一批用不到的大模块**。PySide6-Essentials 已不含 WebEngine，
  但 numpy / tkinter 这类如果被间接 drag 进来会让体积翻倍。

* **不用 UPX**。压缩 Qt 的 DLL 极易触发杀软误报，省下的体积不值这个麻烦。
"""

import os
import sys

# ---------------------------------------------------------------- 选项与路径
ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))  # noqa: F821 - PyInstaller 注入
sys.path.insert(0, ROOT)

ONEFILE = os.environ.get("LINX_ONEFILE", "") == "1"
WINDOWED = os.environ.get("LINX_WINDOWED", "") == "1"

ICON = os.path.join(ROOT, "packaging", "linx.ico")
ICON_ARG = ICON if os.path.exists(ICON) else None

VERSION_FILE = os.path.join(ROOT, "packaging", "version_info.txt")
VERSION_ARG = VERSION_FILE if os.path.exists(VERSION_FILE) else None


# ---------------------------------------------------------------- 分析
hiddenimports = [
    # psutil 用于枚举网卡与掩码；缺省时 transport 会退化为"单播探测法"。
    # 显式列出，避免"开发机能用、打包后多网段失效"这类难查的差异。
    "psutil",
    "psutil._pswindows",
    "psutil._pslinux",
    "psutil._psosx",
]

excludes = [
    "matplotlib", "numpy", "scipy", "pandas", "PIL",
    "tkinter", "test", "unittest", "pydoc", "doctest",
    "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.QtWebChannel",
    "PySide6.QtQml", "PySide6.QtQuick", "PySide6.QtQuick3D", "PySide6.QtQuickWidgets",
    "PySide6.Qt3DCore", "PySide6.Qt3DRender", "PySide6.QtCharts",
    "PySide6.QtDataVisualization", "PySide6.QtMultimedia", "PySide6.QtMultimediaWidgets",
    "PySide6.QtWebSockets", "PySide6.QtSql", "PySide6.QtTest", "PySide6.QtPdf",
    "PySide6.QtPdfWidgets", "PySide6.QtDesigner", "PySide6.QtBluetooth",
    "PySide6.QtNfc", "PySide6.QtSerialPort", "PySide6.QtPositioning",
    "PySide6.QtLocation", "PySide6.QtSensors", "PySide6.QtOpenGL",
    "PySide6.QtOpenGLWidgets", "PySide6.QtHelp", "PySide6.QtUiTools",
    "PySide6.QtSvgWidgets", "PySide6.QtXml", "PySide6.QtRemoteObjects",
    "PySide6.QtScxml", "PySide6.QtStateMachine", "PySide6.QtSpatialAudio",
    "PySide6.QtTextToSpeech", "PySide6.QtHttpServer", "PySide6.QtNetworkAuth",
]

# §2.34：原版图标位图资源已**整体移除**（版权风险 —— 那是从原版飞秋抠出来的
# 1:1 采样图）。全 UI 改用自绘单色矢量（跟随皮肤配色），不再引用任何原版素材。
#
# §2.178：例外是**用户自己提供的**全彩小图（`linx/assets/icons/*.png`，
# 比如"窗口抖动"那张表情）。这些必须打进产物，否则打包版里只能退回自绘图标。
# §2.246：原版表情 GIF 已整体移除，表情显示回退 Unicode emoji，不再随包分发。
_ASSETS_DIR = os.path.join(ROOT, "linx", "assets")
_I18N_DIR = os.path.join(ROOT, "linx", "i18n")
DATAS = []
if os.path.isdir(_ASSETS_DIR):
    DATAS.append((_ASSETS_DIR, os.path.join("linx", "assets")))
# ★ 1.9.81（§2.241）：**JSON 词典必须显式列为 datas**。
# PyInstaller 只把 .py 收进 PYZ，en.json 不会自动跟进去 —— 1.9.80 源码英文全对，
# 打包版却因读不到词典而全量回退中文（用户实测："哪里变成英文了"）。
if os.path.isdir(_I18N_DIR):
    for _name in sorted(os.listdir(_I18N_DIR)):
        if _name.endswith(".json"):
            DATAS.append(
                (os.path.join(_I18N_DIR, _name), os.path.join("linx", "i18n"))
            )

a = Analysis(  # noqa: F821 - PyInstaller 注入
    [os.path.join(ROOT, "main.py")],
    pathex=[ROOT],
    binaries=[],
    datas=DATAS,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)  # noqa: F821

_EXE_KWARGS = dict(
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,               # 见文件头说明：UPX 压缩 Qt 库易被杀软误报
    console=not WINDOWED,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=ICON_ARG,
    version=VERSION_ARG,
)

if ONEFILE:
    # 单文件：不 exclude_binaries，依赖全部塞进 exe
    exe = EXE(  # noqa: F821
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name="LinX",
        **_EXE_KWARGS,
    )
else:
    # 目录版：exe 只放引导代码，依赖放在旁边的 _internal/
    exe = EXE(  # noqa: F821
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="LinX",
        **_EXE_KWARGS,
    )
    coll = COLLECT(  # noqa: F821
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=False,
        upx_exclude=[],
        name="LinX",
    )
