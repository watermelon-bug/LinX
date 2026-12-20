"""聊天记录与联系人持久化（SQLite）。

飞秋把数据放在 ``<程序目录>\\linx\\db\\winfo.db``（[RE] 来自字符串资源），
本复刻默认也放程序目录 —— 就是**工作目录**（可执行文件所在目录）下的
``linx.db``（§2.77）；只有那里不可写时（装在 Program Files、只读盘、
沙箱）才回落到用户数据目录，否则程序直接起不来。

表设计：
  peers        好友/联系人（含备注、分组、静止状态）
  groups       分组
  messages     聊天记录（按 peer_ip + 时间索引）
  transfers    传输记录（支持"重发"与"断点续传"）
  offline      离线待发队列

并发策略：SQLite 单写多读，这里用一把写锁串行化写入；
连接设置 ``check_same_thread=False`` 并显式加锁，避免 UI 与网络线程互相踩。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from typing import Iterable, Optional

from ..model.message import Direction, Message, MessageKind, MessageState
from ..model.notice import receive_done_text
from ..model.peer import Peer
from ..protocol.attachment import Attachment, FileType
from .config import data_dir

log = logging.getLogger("linx.store")

SCHEMA_VERSION = 4

#: 版本 1 以后的加列迁移：(表, 列, 列定义)。
#:
#: ``CREATE TABLE IF NOT EXISTS`` 对**已存在**的表什么都不做，所以给老库
#: 补列只能靠 ``ALTER TABLE``。写成幂等的：先查 ``PRAGMA table_info``，
#: 缺了才加。老库照旧能用，崩不了。
_ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    # v2：原始正文（含 {/font;...;} 富文本标记）  [RE]
    ("messages", "rich", "TEXT NOT NULL DEFAULT ''"),
    # v4：本地系统提示的附加信息（§2.79，接收完成时存保存路径）
    ("messages", "note", "TEXT NOT NULL DEFAULT ''"),
    # v5：多人发送标记（§2.144）。不落库的话，关掉聊天窗再打开
    #     「(多人发送)」就没了 —— 和"待接收文件关窗即消失"同一类毛病。
    ("messages", "multicast", "INTEGER NOT NULL DEFAULT 0"),
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS groups (
    name       TEXT PRIMARY KEY,
    collapsed  INTEGER NOT NULL DEFAULT 0,
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS peers (
    ip           TEXT PRIMARY KEY,
    name         TEXT NOT NULL DEFAULT '',
    host         TEXT NOT NULL DEFAULT '',
    login_name   TEXT NOT NULL DEFAULT '',
    grp          TEXT NOT NULL DEFAULT '我的好友',
    signature    TEXT NOT NULL DEFAULT '',
    version      TEXT NOT NULL DEFAULT '',
    note         TEXT NOT NULL DEFAULT '',
    locked       INTEGER NOT NULL DEFAULT 0,
    last_seen    REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS messages (
    uid        TEXT PRIMARY KEY,
    peer_ip    TEXT NOT NULL,
    direction  TEXT NOT NULL,
    kind       TEXT NOT NULL,
    state      TEXT NOT NULL,
    body       TEXT NOT NULL DEFAULT '',
    packet_no  INTEGER NOT NULL DEFAULT 0,
    peer_name  TEXT NOT NULL DEFAULT '',
    peer_host  TEXT NOT NULL DEFAULT '',
    attachments TEXT NOT NULL DEFAULT '',
    font_family TEXT NOT NULL DEFAULT '',
    font_size  INTEGER NOT NULL DEFAULT 0,
    font_color TEXT NOT NULL DEFAULT '',
    rich       TEXT NOT NULL DEFAULT '',
    note       TEXT NOT NULL DEFAULT '',
    multicast  INTEGER NOT NULL DEFAULT 0,
    ts         REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_peer_ts ON messages(peer_ip, ts);
CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages(ts);

CREATE TABLE IF NOT EXISTS transfers (
    uid         TEXT PRIMARY KEY,
    peer_ip     TEXT NOT NULL,
    file_id     INTEGER NOT NULL DEFAULT 0,
    name        TEXT NOT NULL DEFAULT '',
    size        INTEGER NOT NULL DEFAULT 0,
    direction   TEXT NOT NULL,
    state       TEXT NOT NULL,
    local_path  TEXT NOT NULL DEFAULT '',
    transferred INTEGER NOT NULL DEFAULT 0,
    ts          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_transfers_ts ON transfers(ts);

CREATE TABLE IF NOT EXISTS offline_queue (
    uid       TEXT PRIMARY KEY,
    peer_ip   TEXT NOT NULL,
    body      TEXT NOT NULL DEFAULT '',
    ts        REAL NOT NULL
);

-- 「消空内容」的游标（§2.73）：每个对端记一个时间点，聊天窗重开时只显示
-- 这个点**之后**的消息。记录本身一条都不删（「记录」里照样能查）。
CREATE TABLE IF NOT EXISTS view_clear (
    peer_ip  TEXT PRIMARY KEY,
    ts       REAL NOT NULL
);
"""


class History:
    """聊天记录 / 联系人存储。"""

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = path or os.path.join(data_dir(), "linx.db")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._lock = threading.RLock()
        #: 「保存聊天记录」开关（系统设置页，§2.33）——False 时不落库
        self.record_enabled: bool = True
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        # WAL 模式让读写并发更顺畅；断电安全性也更好
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.Error:
            pass
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._migrate()
            cur = self._conn.execute("SELECT value FROM meta WHERE key='schema'")
            row = cur.fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO meta(key, value) VALUES('schema', ?)",
                    (str(SCHEMA_VERSION),),
                )
            else:
                self._conn.execute(
                    "UPDATE meta SET value=? WHERE key='schema'",
                    (str(SCHEMA_VERSION),),
                )
            self._conn.commit()

    def _migrate(self) -> None:
        """给老库补上后加的列（幂等）。"""
        for table, column, definition in _ADDED_COLUMNS:
            cur = self._conn.execute(f"PRAGMA table_info({table})")
            existing = {r["name"] for r in cur.fetchall()}
            if not existing:
                continue  # 表还不存在，_SCHEMA 已经建好了带新列的版本
            if column in existing:
                continue
            self._conn.execute(
                f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
            )
            log.info("历史库迁移：%s 表补列 %s", table, column)

    def close(self) -> None:
        with self._lock:
            conn = self._conn
            if conn is None:
                return          # 可重复调用（重启 / 退出可能各调一次）
            self._conn = None
            try:
                conn.commit()
            except sqlite3.Error:
                pass
            conn.close()

    def reopen(self) -> None:
        """重新打开同一个库文件（重启失败回滚用）。已打开则什么也不做。

        ★ 1.9.95（§2.259）：重启前必须把库关掉，否则新实例 ``_init_schema()``
          会撞 ``database is locked``；回滚时又得原地重开，**不能换对象** ——
          引擎和界面都持有这个 ``History`` 的引用。
        """
        with self._lock:
            if self._conn is not None:
                return
            self._conn = sqlite3.connect(self.path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=NORMAL")
            except sqlite3.Error:
                pass
            self._init_schema()

    def flush(self) -> None:
        """把 WAL 里的改动落盘。程序退出前调用一次即可。"""
        with self._lock:
            if self._conn is None:
                return
            try:
                self._conn.commit()
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                log.debug("WAL checkpoint 失败", exc_info=True)

    # ------------------------------------------------------------------
    # 联系人
    # ------------------------------------------------------------------

    def save_peer(self, peer: Peer) -> None:
        # ★ 1.9.76（§2.230）：**回环地址不落库**。
        #   `127.0.0.1` 只可能是本机自己（含测试夹具 / 单机联调实例）。
        #   以前会存下来，于是测试夹具的身份（`A` / `ha`）永久留在用户好友列表里，
        #   用户看到的就是"凭空多出一个 A 用户"。
        if (peer.ip or "").strip().lower() in ("127.0.0.1", "localhost"):
            return
        with self._lock:
            if self._conn is None:
                return
            self._conn.execute(
                """
                INSERT INTO peers(ip, name, host, login_name, grp, signature,
                                  version, note, locked, last_seen)
                VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(ip) DO UPDATE SET
                    name=excluded.name, host=excluded.host,
                    login_name=excluded.login_name, grp=excluded.grp,
                    signature=excluded.signature, version=excluded.version,
                    note=excluded.note, locked=excluded.locked,
                    last_seen=excluded.last_seen
                """,
                (
                    peer.ip, peer.name, peer.host, peer.login_name, peer.group,
                    peer.signature, peer.version, peer.note,
                    1 if peer.locked else 0, peer.last_seen,
                ),
            )
            self._conn.commit()

    def load_peers(self) -> list[Peer]:
        with self._lock:
            if self._conn is None:
                return []
            # 顺手清掉历史版本存进来的回环条目（§2.230）
            self._conn.execute(
                "DELETE FROM peers WHERE ip IN ('127.0.0.1','localhost')"
            )
            cur = self._conn.execute("SELECT * FROM peers ORDER BY name")
            return [_peer_from_row(r) for r in cur.fetchall()]

    def set_note(self, ip: str, note: str) -> None:
        with self._lock:
            if self._conn is None:
                return
            self._conn.execute("UPDATE peers SET note=? WHERE ip=?", (note, ip))
            self._conn.commit()

    def delete_peer(self, ip: str) -> None:
        with self._lock:
            if self._conn is None:
                return
            self._conn.execute("DELETE FROM peers WHERE ip=?", (ip,))
            self._conn.commit()

    # ------------------------------------------------------------------
    # 分组
    # ------------------------------------------------------------------

    def ensure_group(self, name: str) -> None:
        with self._lock:
            if self._conn is None:
                return
            self._conn.execute(
                "INSERT OR IGNORE INTO groups(name) VALUES(?)", (name,)
            )
            self._conn.commit()

    def list_groups(self) -> list[tuple[str, bool]]:
        with self._lock:
            if self._conn is None:
                return []
            cur = self._conn.execute(
                "SELECT name, collapsed FROM groups ORDER BY sort_order, name"
            )
            return [(r["name"], bool(r["collapsed"])) for r in cur.fetchall()]

    def rename_group(self, old: str, new: str) -> None:
        with self._lock:
            if self._conn is None:
                return
            self._conn.execute("UPDATE groups SET name=? WHERE name=?", (new, old))
            self._conn.execute("UPDATE peers SET grp=? WHERE grp=?", (new, old))
            self._conn.commit()

    def delete_group(self, name: str) -> None:
        """删除分组，组内成员回到默认分组（不删好友）。"""
        with self._lock:
            if self._conn is None:
                return
            self._conn.execute("DELETE FROM groups WHERE name=?", (name,))
            self._conn.execute(
                "UPDATE peers SET grp='我的好友' WHERE grp=?", (name,)
            )
            self._conn.commit()

    # ------------------------------------------------------------------
    # 消息
    # ------------------------------------------------------------------

    def add_message(self, msg: Message) -> None:
        if not self.record_enabled or not getattr(msg, "_persist", True):
            return
        atts = _encode_attachments(msg.attachments)
        with self._lock:
            if self._conn is None:
                return
            self._conn.execute(
                """
                INSERT OR REPLACE INTO messages(
                    uid, peer_ip, direction, kind, state, body, packet_no,
                    peer_name, peer_host, attachments,
                    font_family, font_size, font_color, rich, note, multicast, ts)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    msg.uid, msg.peer_ip, msg.direction.value, msg.kind.value,
                    msg.state.value, msg.text, msg.packet_no,
                    msg.peer_name, msg.peer_host, atts,
                    msg.font_family, msg.font_size, msg.font_color,
                    msg.rich_source, msg.note, 1 if msg.multicast else 0, msg.timestamp,
                ),
            )
            self._conn.commit()

    def update_message_state(self, uid: str, state: MessageState) -> None:
        with self._lock:
            if self._conn is None:
                return
            self._conn.execute(
                "UPDATE messages SET state=? WHERE uid=?", (state.value, uid)
            )
            self._conn.commit()

    def recent_messages(
        self, peer_ip: str, limit: int = 200, since: float = 0.0
    ) -> list[Message]:
        """最近 ``limit`` 条消息，正序。

        :param since: 只取 ``ts > since`` 的消息 —— 「消空内容」用这个时间点
            把清空之前的记录挡在聊天窗外面（§2.73），记录本身不删。
        """
        with self._lock:
            if self._conn is None:
                return []
            cur = self._conn.execute(
                """
                SELECT * FROM (
                    SELECT * FROM messages WHERE peer_ip=? AND ts>?
                    ORDER BY ts DESC LIMIT ?
                ) ORDER BY ts ASC
                """,
                (peer_ip, since, limit),
            )
            return [_message_from_row(r) for r in cur.fetchall()]

    # ---- 「消空内容」游标（§2.73）----

    def mark_view_cleared(self, peer_ip: str, ts: Optional[float] = None) -> float:
        """记下"这个对端在 ``ts`` 之前的内容已经在聊天窗里消掉了"。"""
        stamp = time.time() if ts is None else ts
        with self._lock:
            if self._conn is None:
                return stamp
            self._conn.execute(
                "INSERT OR REPLACE INTO view_clear(peer_ip, ts) VALUES(?,?)",
                (peer_ip, stamp),
            )
            self._conn.commit()
        return stamp

    def view_cleared_at(self, peer_ip: str) -> float:
        """聊天窗该从哪个时间点之后开始显示（没消空过就是 0）。"""
        with self._lock:
            if self._conn is None:
                return 0.0
            row = self._conn.execute(
                "SELECT ts FROM view_clear WHERE peer_ip=?", (peer_ip,)
            ).fetchone()
        return float(row["ts"]) if row else 0.0

    def clear_view_cursor(self, peer_ip: str) -> None:
        """把游标撤掉（现在没界面用到，留给"恢复显示"这类将来功能）。"""
        with self._lock:
            if self._conn is None:
                return
            self._conn.execute("DELETE FROM view_clear WHERE peer_ip=?", (peer_ip,))
            self._conn.commit()

    # ---- 聊天记录窗口用（§2.74）----

    def message_peers(self) -> list[dict]:
        """有聊天记录的对端列表 —— 原版记录窗左边那张「用户名/主机/登录名」表。

        以 ``messages`` 表为准（没聊过的人不进列表，和原版一致），
        名字/主机名取该对端消息里记的最近一条；登录名 messages 里没有，
        由调用方从 ``peers`` 表补。
        """
        with self._lock:
            if self._conn is None:
                return []
            cur = self._conn.execute(
                """
                SELECT peer_ip,
                       COUNT(*) AS n,
                       MAX(ts)  AS last_ts,
                       MAX(peer_name) AS name,
                       MAX(peer_host) AS host
                FROM messages GROUP BY peer_ip ORDER BY last_ts DESC
                """
            )
            return [dict(r) for r in cur.fetchall()]

    def maintain(self) -> str:
        """「修复日志文件」：校验 + 压实数据库（原版修的是 txt 日志）。"""
        with self._lock:
            if self._conn is None:
                return "失败：数据库已关闭"
            try:
                row = self._conn.execute("PRAGMA integrity_check").fetchone()
                status = (row[0] if row else "unknown")
                self._conn.commit()
                self._conn.execute("VACUUM")
                return status
            except sqlite3.Error as exc:  # pragma: no cover - 磁盘故障才会到这
                return f"失败：{exc}"

    def search_messages(
        self, keyword: str, peer_ip: Optional[str] = None, limit: int = 500
    ) -> list[Message]:
        """关键词搜索聊天记录（飞秋"查看全部聊天记录"）。"""
        escaped = (
            keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        pattern = f"%{escaped}%"
        with self._lock:
            if self._conn is None:
                return []
            if peer_ip:
                cur = self._conn.execute(
                    "SELECT * FROM messages WHERE body LIKE ? ESCAPE '\\' "
                    "AND peer_ip=? ORDER BY ts DESC LIMIT ?",
                    (pattern, peer_ip, limit),
                )
            else:
                cur = self._conn.execute(
                    "SELECT * FROM messages WHERE body LIKE ? ESCAPE '\\' "
                    "ORDER BY ts DESC LIMIT ?",
                    (pattern, limit),
                )
            return [_message_from_row(r) for r in cur.fetchall()]

    def clear_history(self, peer_ip: Optional[str] = None) -> None:
        with self._lock:
            if self._conn is None:
                return
            if peer_ip:
                self._conn.execute("DELETE FROM messages WHERE peer_ip=?", (peer_ip,))
            else:
                self._conn.execute("DELETE FROM messages")
            self._conn.commit()

    def stats(self) -> dict[str, int]:
        with self._lock:
            if self._conn is None:
                return {}
            out = {}
            for table in ("peers", "groups", "messages", "transfers"):
                cur = self._conn.execute(f"SELECT COUNT(*) AS c FROM {table}")
                out[table] = int(cur.fetchone()["c"])
            return out

    # ------------------------------------------------------------------
    # 传输记录（支持"重发"）
    # ------------------------------------------------------------------

    def save_transfer(
        self,
        uid: str,
        peer_ip: str,
        attachment: Attachment,
        direction: Direction,
        state: str,
        local_path: str,
        transferred: int,
    ) -> None:
        with self._lock:
            if self._conn is None:
                return
            self._conn.execute(
                """
                INSERT OR REPLACE INTO transfers(
                    uid, peer_ip, file_id, name, size, direction, state,
                    local_path, transferred, ts)
                VALUES(?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    uid, peer_ip, attachment.file_id, attachment.name,
                    attachment.size, direction.value, state,
                    local_path, transferred, time.time(),
                ),
            )
            self._conn.commit()

    def pending_transfers(self) -> list[sqlite3.Row]:
        """未完成的传输，用于断点续传。"""
        with self._lock:
            if self._conn is None:
                return []
            cur = self._conn.execute(
                "SELECT * FROM transfers WHERE state IN ('pending','active','paused')"
            )
            return list(cur.fetchall())

    def transfer_local_path(self, peer_ip: str, name: str) -> str:
        """按 (对端, 附件名) 找这条传输落盘的本地路径；没有返回空串。

        为什么需要它：**收到的图**落盘时被改名成 ``linx-<传输号>-<哈希>.jpg``，
        而消息附件里记的是对端发来的原名（``截图-….jpg``）。两者对不上，
        只按消息里的名字在目录里找是永远找不着的 —— 传输表里两个名字都在，
        这里就是拿它当桥（§2.71）。
        """
        if not name:
            return ""
        with self._lock:
            if self._conn is None:
                return ""
            row = self._conn.execute(
                "SELECT local_path FROM transfers WHERE peer_ip=? AND name=? "
                "AND local_path<>'' ORDER BY ts DESC LIMIT 1",
                (peer_ip, name),
            ).fetchone()
        return (row["local_path"] or "") if row else ""

    # ------------------------------------------------------------------
    # 离线待发队列
    # ------------------------------------------------------------------

    def enqueue_offline(self, uid: str, peer_ip: str, body: str) -> None:
        with self._lock:
            if self._conn is None:
                return
            self._conn.execute(
                "INSERT OR REPLACE INTO offline_queue(uid, peer_ip, body, ts) "
                "VALUES(?,?,?,?)",
                (uid, peer_ip, body, time.time()),
            )
            self._conn.commit()

    def dequeue_offline(self, peer_ip: str) -> list[str]:
        with self._lock:
            if self._conn is None:
                return []
            cur = self._conn.execute(
                "SELECT uid, body FROM offline_queue WHERE peer_ip=? ORDER BY ts",
                (peer_ip,),
            )
            rows = cur.fetchall()
            if rows:
                self._conn.executemany(
                    "DELETE FROM offline_queue WHERE uid=?",
                    [(r["uid"],) for r in rows],
                )
                self._conn.commit()
            return [r["body"] for r in rows]

    # ------------------------------------------------------------------
    # 备份 / 还原（对应飞秋"备份还原数据"）
    # ------------------------------------------------------------------

    def backup_to(self, target: str) -> None:
        """用 SQLite 原生备份 API 导出，保证一致性快照。"""
        with self._lock:
            if self._conn is None:
                raise RuntimeError("聊天记录未打开")
            dest = sqlite3.connect(target)
            try:
                self._conn.backup(dest)
            finally:
                dest.close()

    #: 还原前来源库必须有的表（缺一个就不是本程序的聊天库）
    _RESTORE_TABLES = frozenset({"meta", "messages", "peers"})

    def restore_from(self, source: str) -> None:
        """校验来源是本程序的库 → 备份当前库 → 覆盖。坏文件抛异常，不碰当前数据。"""
        if not os.path.isfile(source):
            raise ValueError(f"找不到备份文件：{source}")
        src = sqlite3.connect(source)
        try:
            tables = {
                row[0]
                for row in src.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if not self._RESTORE_TABLES <= tables:
                raise ValueError("选中的不是本程序的聊天数据备份")
            with self._lock:
                if self._conn is None:
                    raise RuntimeError("聊天记录未打开")
                backup = sqlite3.connect(
                    f"{self.path}.before-restore-{time.strftime('%Y%m%d-%H%M%S')}"
                )
                try:
                    self._conn.backup(backup)
                finally:
                    backup.close()
                src.backup(self._conn)
        finally:
            src.close()


# --------------------------------------------------------------------------
# 行 -> 对象
# --------------------------------------------------------------------------


def _peer_from_row(row: sqlite3.Row) -> Peer:
    return Peer(
        ip=row["ip"],
        name=row["name"],
        host=row["host"],
        login_name=row["login_name"],
        group=row["grp"],
        signature=row["signature"],
        version=row["version"],
        note=row["note"],
        locked=bool(row["locked"]),
        last_seen=row["last_seen"],
    )


def _encode_attachments(atts: Iterable[Attachment]) -> str:
    """附件序列化成 **JSON**。

    ★ 1.5.10 之前是 ``file_id_hex/name/size`` 用分号分隔 —— **不带 ``local_path``**。
    后果是重开聊天窗时内嵌图片找不到本地文件（``inline_image_path`` 返回空），
    图片退化成附件行、正文里那串占位标记 ``/~#>tid<B~`` 直接显示在界面上。
    用户实测（Windows / Linux 都中）："截图发送后关窗口再打开，对话内容就变成了…"。

    换成 JSON 还顺手解决了两个老问题：文件名里的 ``;`` 不再截断，目录附件的
    ``file_type`` 也能存下来（以前读回来一律是普通文件）。
    """
    atts = list(atts)
    if not atts:
        return ""
    return json.dumps(
        [
            {
                "id": a.file_id,
                "name": a.name,
                "size": a.size,
                "mtime": a.mtime,
                "type": int(a.file_type),
                "path": a.local_path or "",
                "child": a.child_count,
            }
            for a in atts
        ],
        ensure_ascii=False,
    )


def _decode_attachments(raw: str) -> list[Attachment]:
    """反序列化附件；兼容老库的 ``file_id_hex/name/size`` 分号格式。"""
    raw = (raw or "").strip()
    if not raw:
        return []

    if raw.startswith("["):
        try:
            items = json.loads(raw)
        except ValueError:
            log.warning("附件字段不是合法 JSON，按空处理：%r", raw[:80])
            return []
        out: list[Attachment] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                out.append(
                    Attachment(
                        file_id=int(item.get("id") or 0),
                        name=str(item.get("name") or ""),
                        size=int(item.get("size") or 0),
                        mtime=int(item.get("mtime") or 0),
                        file_type=FileType(int(item.get("type") or 0)),
                        local_path=str(item.get("path") or "") or None,
                        child_count=int(item.get("child") or 0),
                    )
                )
            except (TypeError, ValueError):
                continue
        return out

    # --- 老格式（1.5.9 及以前）：file_id_hex/name/size ; … ---
    legacy: list[Attachment] = []
    for item in raw.split(";"):
        if not item:
            continue
        parts = item.split("/")
        if len(parts) < 2:
            continue
        try:
            file_id = int(parts[0], 16)
            size = int(parts[2]) if len(parts) > 2 else 0
        except ValueError:
            continue
        legacy.append(Attachment(file_id=file_id, name=parts[1], size=size))
    return legacy


def _message_from_row(row: sqlite3.Row) -> Message:
    attachments = _decode_attachments(row["attachments"])

    return Message(
        uid=row["uid"],
        peer_ip=row["peer_ip"],
        direction=Direction(row["direction"]),
        kind=MessageKind(row["kind"]),
        state=MessageState(row["state"]),
        text=row["body"],
        packet_no=row["packet_no"],
        peer_name=row["peer_name"],
        peer_host=row["peer_host"],
        attachments=attachments,
        font_family=row["font_family"],
        font_size=row["font_size"],
        font_color=row["font_color"],
        rich_source=row["rich"],
        note=row["note"] if "note" in row.keys() else "",
        # 老库（v5 之前的）没有这一列 —— 用 keys() 判，别直接下标。
        multicast=bool(row["multicast"]) if "multicast" in row.keys() else False,
        timestamp=row["ts"],
    )


def export_messages_to_text(rows: Iterable[Message], peer_label: str) -> str:
    """导出为纯文本聊天记录（飞秋的 log(%s).txt 格式思路）。

    窗口抖动、附件这类"没有正文"的消息也要留痕 ——
    否则导出的记录会出现一堆空行，看不出当时发生过什么。
    """
    lines = [f"# 与 {peer_label} 的聊天记录", ""]
    for m in rows:
        who = "我" if m.direction == Direction.OUT else peer_label
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(m.timestamp))

        parts: list[str] = []
        if m.kind == MessageKind.KNOCK:
            parts.append("[窗口抖动]")
        if m.kind == MessageKind.SYSTEM:
            # §2.79：本地提示（已开始接收 / 接收完成 / 已删除…）也是一条记录，
            # 但**没有收发双方**，别写成「haha: ⓘ 已开始接收…」那种四不像。
            note = receive_done_text(m.text, m.note) if m.note else m.text
            lines.append(f"[{stamp}] ⓘ {note}")
            continue
        if m.text:
            parts.append(m.text)
        if m.attachments:
            parts.append("[文件] " + "、".join(a.name for a in m.attachments))
        body = " ".join(parts) or "[空消息]"

        lines.append(f"[{stamp}] {who}: {body}")
    return "\n".join(lines)
