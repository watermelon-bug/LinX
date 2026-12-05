"""跨平台打包脚本。

    python packaging/build.py                 # 目录版（推荐）
    python packaging/build.py --onefile       # 单文件版
    python packaging/build.py --windowed      # 不显示控制台窗口
    python packaging/build.py --clean         # 先清掉 build/ 与 dist/

做的事：

  1. 用 Qt 离屏渲染生成 ``packaging/linx.ico``（多尺寸）与应用图标 png。
     图标是代码画的，所以"生成图标"这一步必须在打包时跑一次——
     好处是仓库里不需要存二进制资源，换皮肤配色时图标也跟着变。
     ⚠️ 渲染放在**子进程**里跑：Qt 在缺 ``QGuiApplication`` 时会直接
     ``abort()``（退出码 127，不抛异常），父进程兜不住。详见
     :func:`_render_icon_child`。
  2. 写 Windows 版本信息（产品名/版本/版权）。
  3. 调 PyInstaller。**用跑本脚本的解释器**去调，不查 PATH ——
     否则可能用另一个 Python 的 PyInstaller 去打包，而依赖装在别处。
  4. 校验产物体积，并把体积明细打印出来（避免哪天被间接依赖撑爆却不知道）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGING = os.path.join(ROOT, "packaging")
sys.path.insert(0, ROOT)

APP_NAME = "LinX"
APP_VERSION = "1.9.76"
APP_PUBLISHER = "LinX Contributors"
#: ★ 1.9.37（§2.185）：**用户可见**文案，不许出现「飞秋」（项目铁律，1.9.7 起）。
#: 它会被写进 exe 的 VersionInfo（FileDescription），而 Windows 的通知气泡
#: **标题行显示的就是这个**——用户 2026-11-22 截图：`邻讯 LinX —— 兼容飞秋/IPMSG
#: 协议的局…`。界面里的字符串早就换了，漏的是打包元数据这一层。
APP_DESCRIPTION = "邻讯 LinX —— IPMSG 协议的局域网即时通讯"

#: 改名前的程序目录名（``dist_v144/FeiQ-Py``）。**找上一版数据时要看它。**
OLD_APP_NAME = "FeiQ-Py"


# --------------------------------------------------------------------------
# 图标
# --------------------------------------------------------------------------


#: 图标产物路径（父进程与子进程共用）
ICO_PATH = os.path.join(PACKAGING, "linx.ico")
PNG_PATH = os.path.join(PACKAGING, "linx.png")


def _render_icon_child() -> int:
    """子进程入口：真正用 Qt 离屏渲染图标。**只能由 generate_icon() 调起。**

    为什么要拆成子进程 —— 这不是洁癖，是被咬过一次：

    画 ``QPixmap`` 之前**必须先有 QGuiApplication**。没有的话 Qt 会走
    ``qFatal`` → ``abort()``，进程**直接死掉，退出码 127**，
    既不抛 Python 异常也不打 traceback。于是 ``try/except Exception``
    完全拦不住，"打包脚本什么都没说就没了"。

    所以在 Python 层面**无法**用 try/except 兜住这类 Qt 致命错误。
    放进子进程后，最坏情况只是这一步以非零码返回，父进程照常继续打包
    （图标是可选的，spec 会在文件不存在时退回默认图标）。
    """
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtGui import QGuiApplication

    from linx.ui.theme import get_palette
    from linx.ui.tray import _render_icon

    # ★ 关键的一行：没有它，下面的 _render_icon 会让进程 abort（退出码 127）
    app = QGuiApplication.instance() or QGuiApplication([])
    _ = app

    palette = get_palette("crystal")
    sizes = (16, 24, 32, 48, 64, 128, 256)
    pixmaps = [_render_icon(palette, s) for s in sizes]
    # Qt 存 .ico 只支持单图，所以主图取最大尺寸，其余交给系统缩放
    largest = pixmaps[-1]
    if not largest.save(ICO_PATH, "ICO"):
        print("[图标] .ico 保存失败", file=sys.stderr)
        return 1
    largest.save(PNG_PATH, "PNG")
    return 0


def generate_icon() -> str | None:
    """生成 .ico 与 .png。失败返回 None（**不阻断打包**）。

    实际渲染放在子进程里跑，原因见 :func:`_render_icon_child`。
    """
    child_env = dict(os.environ)
    child_env.setdefault("QT_QPA_PLATFORM", "offscreen")
    try:
        result = subprocess.run(
            [sys.executable, os.path.abspath(__file__), "--render-icon"],
            cwd=ROOT,
            env=child_env,
            capture_output=True,
            text=True,
            timeout=180,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[图标] 跳过（无法启动渲染子进程：{exc}）")
        return None

    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        print(f"[图标] 跳过（渲染子进程退出码 {result.returncode}）")
        if detail:
            print(f"        {detail.splitlines()[-1]}")
        return None

    if not os.path.exists(ICO_PATH):
        print("[图标] 跳过（子进程没报错，但没产出 .ico）")
        return None

    size = os.path.getsize(ICO_PATH)
    print(f"[图标] 已生成 {os.path.relpath(ICO_PATH, ROOT)}（{size / 1024:.1f} KB）")
    return ICO_PATH


# --------------------------------------------------------------------------
# Windows 版本信息
# --------------------------------------------------------------------------

_VERSION_TEMPLATE = """\
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers=({v[0]}, {v[1]}, {v[2]}, 0),
    prodvers=({v[0]}, {v[1]}, {v[2]}, 0),
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        '080404B0',
        [StringStruct('CompanyName', '{publisher}'),
         StringStruct('FileDescription', '{description}'),
         StringStruct('FileVersion', '{version}'),
         StringStruct('InternalName', '{name}'),
         StringStruct('LegalCopyright', 'MIT License'),
         StringStruct('OriginalFilename', '{name}.exe'),
         StringStruct('ProductName', '{name}'),
         StringStruct('ProductVersion', '{version}')])
    ]),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])
  ]
)
"""


def write_version_info() -> str:
    parts = [int(p) for p in APP_VERSION.split(".")]
    while len(parts) < 3:
        parts.append(0)
    text = _VERSION_TEMPLATE.format(
        v=tuple(parts[:3]),
        publisher=APP_PUBLISHER,
        description=APP_DESCRIPTION,
        version=APP_VERSION,
        name=APP_NAME,
    )
    path = os.path.join(PACKAGING, "version_info.txt")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    print(f"[版本信息] 已写入 {os.path.relpath(path, ROOT)}")
    return path


# --------------------------------------------------------------------------
# 打包
# --------------------------------------------------------------------------


def _pyinstaller_cmd() -> list[str] | None:
    """返回"用**当前解释器**跑 PyInstaller"的命令前缀。

    ⚠️ 这里**刻意不用** ``shutil.which("pyinstaller")``。踩过的坑：
    本机 PATH 里先命中的是**另一个 Python**（系统 3.14）装的 pyinstaller，
    而依赖（PySide6-Essentials）装在跑这个脚本的 venv 里。
    直接调 PATH 上那个，结果是"用 3.14 解释器去打包、却找不到 3.13 环境里的 Qt"，
    报错还绕得很远。

    正确做法：谁在跑本脚本，就用谁去跑 ``-m PyInstaller`` ——
    这样"打包用的解释器"和"装依赖的解释器"必然是同一个。
    """
    try:
        probe = subprocess.run(
            [sys.executable, "-m", "PyInstaller", "--version"],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"无法调用 PyInstaller：{exc}", file=sys.stderr)
        return None
    if probe.returncode != 0:
        return None
    version = (probe.stdout or "").strip().splitlines()
    print(f"[PyInstaller] {version[0] if version else '?'}  "
          f"(解释器 {sys.executable})")
    return [sys.executable, "-m", "PyInstaller"]


def build(onefile: bool, windowed: bool, clean: bool, out_name: str = "dist",
          no_data: bool = False) -> int:
    launcher = _pyinstaller_cmd()
    if launcher is None:
        print(
            "当前解释器里没有 PyInstaller。请用它安装：\n"
            f"    \"{sys.executable}\" -m pip install pyinstaller "
            "-i https://pypi.tuna.tsinghua.edu.cn/simple",
            file=sys.stderr,
        )
        return 2

    build_dir = os.path.join(ROOT, f"build_{out_name}" if out_name != "dist" else "build")
    dist_dir = os.path.join(ROOT, out_name)
    if clean:
        for d in (build_dir, dist_dir):
            if os.path.isdir(d):
                shutil.rmtree(d, ignore_errors=True)
                print(f"[清理] 已删除 {os.path.relpath(d, ROOT)}")

    generate_icon()
    write_version_info()

    cmd = launcher + [
        os.path.join("packaging", "linx.spec"),
        "--noconfirm",
        "--distpath", dist_dir,
        "--workpath", build_dir,
    ]

    # 选项通过环境变量传给 spec（PyInstaller 在传 spec 时会忽略 --onefile 等开关）
    env = dict(os.environ)
    env["LINX_ONEFILE"] = "1" if onefile else "0"
    env["LINX_WINDOWED"] = "1" if windowed else "0"

    print("[PyInstaller] " + " ".join(cmd))
    print(f"[选项] {'单文件' if onefile else '目录版'} / "
          f"{'无控制台' if windowed else '带控制台'}")
    started = time.time()
    result = subprocess.run(cmd, cwd=ROOT, env=env)
    if result.returncode != 0:
        print("\n打包失败，退出码", result.returncode, file=sys.stderr)
        _diagnose_failure(dist_dir, onefile)
        return result.returncode

    elapsed = time.time() - started
    print(f"\n[完成] 耗时 {elapsed:.1f}s")
    if not no_data:
        _carry_over_data(dist_dir, onefile)
    _report_size(dist_dir, onefile)
    return 0


def _diagnose_failure(dist_dir: str, onefile: bool) -> None:
    """失败时给一句"大概率是什么原因" —— 否则只有一个裸退出码，很难查。

    目前只认一种最常见的：**旧产物目录删不掉**。
    PyInstaller 的 COLLECT 阶段会先 ``Removing dir <dist>/LinX``，
    若这一步被拒绝（受限环境、目录被占用、杀软锁定、权限不足），
    日志里只有一行失败，退出码也是笼统的 1，很容易误判成"代码有问题"。
    """
    _ = onefile
    name = "LinX"
    stale = os.path.join(dist_dir, name)
    if os.path.isdir(stale):
        count = sum(len(files) for _d, _s, files in os.walk(stale))
        print(
            f"\n提示：产物目录仍然存在（{os.path.relpath(stale, ROOT)}，"
            f"{count} 个文件）——\n"
            "      PyInstaller 打包前需要先删掉它，而这一步失败了。"
            "常见原因：\n"
            "        · 有正在运行的 LinX.exe 占着文件；\n"
            "        · 目录被资源管理器/杀软锁定；\n"
            "        · 受限环境禁止批量删除。\n"
            "      处理：关掉正在运行的程序，手动删掉该目录，再重跑本脚本。",
            file=sys.stderr,
        )
    else:
        print(
            "      （产物目录不存在，说明失败发生在更早的分析/构建阶段，"
            "请向上翻 PyInstaller 的输出找第一条 ERROR）",
            file=sys.stderr,
        )


def _clear_download_dir(settings_path: str) -> None:
    """把 ``settings.json`` 里的 ``download_dir`` 清空（原子写）。

    打包每一版都是**全新目录**，上一版记下的绝对路径必然失效。留着它比留空
    更糟：程序会往一个可能已被删掉的旧 dist 里写文件，而用户以为"下载失败"。
    写失败不抛 —— 打包不该因为这一步中断。
    """
    try:
        with open(settings_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict) or not data.get("download_dir"):
            return
        data["download_dir"] = ""
        tmp = settings_path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, settings_path)
    except (OSError, ValueError):
        pass


def _carry_over_data(dist_dir: str, onefile: bool) -> None:
    """把**上一版产物目录**里的用户数据搬进新目录。

    ★ 2026-11-14 被用户骂了一次才知道有多坑：绿色版的数据目录就在 exe 边上，
      每打一版都是**全新目录**，所以 ``settings.json``（群列表、共享配置都在里面）
      和 ``linx.db``（聊天记录）根本不会自己跟过来。
      更糟的是程序启动时有一条"从旧位置迁移"的规则，会从
      ``%APPDATA%\\LinX`` 拷一份**几周前**的老配置进来 ——
      用户打开新版看到的是"群都没了"，而不是"这是个空程序"，无从判断。

      所以由打包脚本负责带过去：在新目录里、程序第一次启动之前把上一版的数据
      放好，迁移逻辑就没机会用旧数据覆盖。

    :param onefile: 单文件版的数据在 exe 同级的独立目录，规则不同，不处理。
    """
    if onefile or not os.path.isdir(dist_dir):
        return
    target = os.path.join(dist_dir, APP_NAME)
    if not os.path.isdir(target):
        return
    parent = os.path.dirname(os.path.abspath(dist_dir))
    current = os.path.abspath(dist_dir)
    # ★ 1.9.18（§2.158）：**按版本号选上一版，不要按 mtime 选**。
    #   v164 打包时实测踩到：用户后来又双击过 v162，v162 的 settings.json
    #   被改写到 22:59，比真正上一版 v163（21:58）新 ⇒ 按 mtime 就把
    #   v163 真机跑到 23:13 的 linx.db 漏掉了，新版聊天记录退回一小时前。
    #   copy2 又会把 mtime 一起带过去，时间序本身就不可靠。
    #   键 = (版本号, mtime)：版本号从目录名尾部数字解析，同号才看时间。
    best_key: tuple[int, float] = (-1, 0.0)
    best_dir = ""
    try:
        names = sorted(os.listdir(parent))
    except OSError:
        return
    for name in names:
        path = os.path.join(parent, name)
        if not os.path.isdir(path) or os.path.abspath(path) == current:
            continue
        if not name.startswith("dist"):
            continue
        # ★ 1.9.0：产物里的程序目录改名成 LinX 了，但**老版本是 FeiQ-Py** ——
        #   找数据时必须两个名字都看，否则从 v144 升上来会当成全新安装。
        settings = None
        for sub in (APP_NAME, OLD_APP_NAME):
            candidate = os.path.join(path, sub, "settings.json")
            if os.path.isfile(candidate):
                settings = candidate
                break
        if settings is None:
            continue
        match = re.search(r"(\d+)\s*$", name)
        version_no = int(match.group(1)) if match else 0
        key = (version_no, os.path.getmtime(settings))
        if key > best_key:
            best_key, best_dir = key, path
    if not best_dir:
        print("[数据] 没找到上一版产物目录，新目录按全新安装处理")
        return

    src = ""
    for sub in (APP_NAME, OLD_APP_NAME):
        if os.path.isfile(os.path.join(best_dir, sub, "settings.json")):
            src = os.path.join(best_dir, sub)
            break
    if not src:
        return

    copied: list[str] = []
    s = os.path.join(src, "settings.json")
    d = os.path.join(target, "settings.json")
    if os.path.isfile(s) and not os.path.isfile(d):
        shutil.copy2(s, d)
        copied.append("settings.json")
        # ★ 1.9.41：`download_dir` 存的是**上一版产物目录里的绝对路径**，
        #   原样带过来就把接收目录指到一个随时会被删的旧 dist 里（交付前还得
        #   手工复位，忘一次就是"下载的文件跑到旧版本目录去了"）。
        #   新目录一律清空，程序会回落到「数据目录/接收文件」。
        _clear_download_dir(d)

    # ★ 1.9.18（§2.158）：**数据库走 SQLite 在线备份，不裸拷 linx.db**。
    #   上一版 exe 常常还在跑（本次 v163 的 WAL 有 783 KB、mtime 比主库
    #   新一小时），主库只是旧快照，最新聊天记录全在 WAL 里：
    #   * 只拷 linx.db ⇒ 丢掉最近一小时；
    #   * 连 WAL 一起拷 ⇒ 会把**别的库**的日志盖到新目录上，且 shm 不配套。
    #   ``backup()`` 会把 WAL 一并 checkpoint 成一个自洽的 linx.db，
    #   即使源库正被别的进程占用也安全。老版库名 feiq.db 一并兼容。
    db_dst = os.path.join(target, "linx.db")
    if not os.path.isfile(db_dst):
        db_src = ""
        for old_name in ("linx.db", "feiq.db"):
            if os.path.isfile(os.path.join(src, old_name)):
                db_src = os.path.join(src, old_name)
                break
        if db_src:
            try:
                import sqlite3

                uri = "file:" + os.path.abspath(db_src).replace("\\", "/") + "?mode=ro"
                ro = sqlite3.connect(uri, uri=True)
                out = sqlite3.connect(db_dst)
                try:
                    ro.backup(out)
                finally:
                    out.close()
                    ro.close()
                copied.append("linx.db（在线备份，含 WAL）")
            except Exception as exc:  # noqa: BLE001 - 打包不该因备份失败中断
                print(f"[数据] 在线备份失败，退回文件拷贝：{exc}", file=sys.stderr)
                if os.path.isfile(db_src) and not os.path.isfile(db_dst):
                    shutil.copy2(db_src, db_dst)
                    copied.append("linx.db")
    for name in ("qss", "skins", "CustomFace", "接收文件"):
        s = os.path.join(src, name)
        if os.path.isdir(s):
            shutil.copytree(s, os.path.join(target, name), dirs_exist_ok=True)
            copied.append(name + "/")
    if copied:
        print(
            f"[数据] 已从 {os.path.basename(best_dir)} 带入："
            f"{'、'.join(copied)}（避免新版「群都没了」）"
        )
    else:
        print(f"[数据] {os.path.basename(best_dir)} 里没有可带的数据")


def _report_size(dist_dir: str, onefile: bool) -> None:
    """打印产物体积，并对异常膨胀给出提示。

    ★ Linux 产物里大量 ``_internal/*.so`` 是**指向 ``PySide6/Qt/lib/`` 的符号链接**
    （PyInstaller 为满足运行时查找路径建的），``os.path.getsize`` 会跟到目标、
    把同一份库算两遍 —— 实测 Linux 版因此虚报成 224.6 MB（真实 152 MB）。
    所以这里**跳过符号链接**：目标本身在遍历中会被算到。
    """
    if not os.path.isdir(dist_dir):
        return
    total = 0
    biggest: list[tuple[str, int]] = []
    for name in os.listdir(dist_dir):
        path = os.path.join(dist_dir, name)
        if os.path.islink(path):
            continue
        if os.path.isfile(path):
            size = os.path.getsize(path)
            total += size
            biggest.append((name, size))
        elif os.path.isdir(path):
            for dirpath, _dirs, files in os.walk(path):
                for fn in files:
                    full = os.path.join(dirpath, fn)
                    if os.path.islink(full):
                        continue  # 见 docstring：符号链接会把体积翻倍
                    size = os.path.getsize(full)
                    total += size
                    rel = os.path.relpath(full, dist_dir)
                    biggest.append((rel, size))

    print(f"[产物] 总体积 {total / 1024 / 1024:.1f} MB")
    biggest.sort(key=lambda kv: kv[1], reverse=True)
    for name, size in biggest[:8]:
        print(f"        {size / 1024 / 1024:7.1f} MB  {name}")

    if total > 260 * 1024 * 1024:
        print(
            "        ⚠ 体积偏大，很可能是某个大依赖被间接打进来了。\n"
            "          检查 packaging/linx.spec 的 excludes 列表。"
        )
    _ = onefile


def _ask_migrate(timeout: float = 60.0) -> bool:
    """打包前问一句：**要不要把上一版的数据迁到新版本**（用户 2026-12-03 要求）。

    * ``Y`` / 直接回车 / **超过 60 秒不回答** → 迁移（数据连续，默认更安全）；
    * ``N`` → 不迁移（按全新安装处理，等同 ``--no-data``）。

    **非交互环境**（CI、被别的脚本调用、stdin 不是终端）没有"回答"这回事，
    直接按默认迁移，绝不在这里卡住 —— 这是打包脚本，卡住比选错更糟。
    想强制不迁移就显式传 ``--no-data``。
    """
    if not sys.stdin or not sys.stdin.isatty():
        print("[数据] 非交互运行 —— 按默认**迁移**（要显式不迁移请传 --no-data）")
        return True

    print(
        f"是否把上一版的数据（聊天记录 / 群 / 共享 / 设置）迁移到新版本？"
        f" [Y/n]（{int(timeout)} 秒不回答 = 迁移）：",
        end="", flush=True,
    )
    buf = ""
    deadline = time.monotonic() + timeout
    while True:
        if time.monotonic() >= deadline:
            print(f"\n[数据] {int(timeout)} 秒无回答 —— 默认**迁移**")
            return True
        ch = _read_key()
        if ch is None:
            time.sleep(0.05)
            continue
        if ch in ("\r", "\n"):
            print()
            break
        if ch in ("\x08", "\x7f"):                 # 退格
            if buf:
                buf = buf[:-1]
                print("\b \b", end="", flush=True)
            continue
        if ch.isprintable():
            buf += ch
            print(ch, end="", flush=True)
    answer = buf.strip().lower()
    migrate = answer not in ("n", "no", "否", "不", "不迁移")
    print("[数据] " + ("迁移上一版数据" if migrate else "按全新安装处理（不迁移）"))
    return migrate


def _read_key() -> str | None:
    """非阻塞读一个键（Windows 用 msvcrt，其它平台用 select+stdin）。"""
    try:
        if os.name == "nt":
            import msvcrt

            if msvcrt.kbhit():
                return msvcrt.getwch()
            return None
        import select

        ready, _, _ = select.select([sys.stdin], [], [], 0)
        return sys.stdin.read(1) if ready else None
    except Exception:                                # noqa: BLE001 - 读键失败按"没按"
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"{APP_NAME} 打包脚本")
    parser.add_argument("--onefile", action="store_true", help="打成单个可执行文件")
    parser.add_argument("--windowed", action="store_true", help="不显示控制台窗口")
    parser.add_argument("--clean", action="store_true", help="打包前清理 build/ 与 dist/")
    parser.add_argument(
        "--migrate",
        action="store_true",
        help=(
            "显式要求把上一版数据（settings.json / linx.db / qss / skins）带进新产物，"
            "跳过打包前那句询问"
        ),
    )
    parser.add_argument(
        "--no-data",
        action="store_true",
        help=(
            "不把上一版目录里的用户数据（settings.json / linx.db / qss / skins）"
            "带进新产物，按全新安装处理"
        ),
    )
    parser.add_argument(
        "--out",
        default="dist",
        metavar="DIR",
        help=(
            "输出目录名（默认 dist）。用于「旧产物删不掉」的环境："
            "PyInstaller 打包前必须删掉同名旧目录，若该删除被环境拦截，"
            "换个新目录名即可绕过（旧产物另行处理）。"
        ),
    )
    parser.add_argument(
        "--render-icon",
        action="store_true",
        help="内部使用：在子进程里渲染图标（不要把 Qt 致命错误带回父进程）",
    )
    args = parser.parse_args(argv)

    if args.render_icon:
        return _render_icon_child()

    # ★ 2026-12-03（用户要求）：打包前问"要不要迁移历史数据"，
    #   60 秒不回答默认迁移；显式 --no-data / --migrate 可跳过询问。
    no_data = args.no_data
    if not args.no_data and not args.migrate:
        no_data = not _ask_migrate(60.0)
    return build(args.onefile, args.windowed, args.clean, args.out, no_data)


if __name__ == "__main__":
    raise SystemExit(main())
