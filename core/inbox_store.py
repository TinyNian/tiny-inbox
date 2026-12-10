#!/usr/bin/env python3
"""Platform-agnostic SQLite store for ~/.agent-inbox.

Provides WAL-backed persistent storage for multi-channel messages (Feishu,
agently-mail, generic IMAP/SMTP, Gmail sync), reply threads, session links,
and one-time lossless migration from legacy inbox.jsonl.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

TIMEZONE = ZoneInfo("Asia/Shanghai")
INBOX_DIR = Path.home() / ".agent-inbox"
DB_PATH = INBOX_DIR / "inbox.db"
LEGACY_JSONL_PATH = INBOX_DIR / "inbox.jsonl"


def now_str() -> str:
    return datetime.now(TIMEZONE).strftime("%Y-%m-%d %H:%M:%S")


def ensure_inbox_dir() -> None:
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(INBOX_DIR, 0o700)


def connect_db(db_path: Path = DB_PATH) -> sqlite3.Connection:
    ensure_inbox_dir()
    conn = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=10000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS messages (
    uid TEXT PRIMARY KEY,
    source TEXT NOT NULL DEFAULT 'lark',
    account TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT '',
    chat_id TEXT NOT NULL DEFAULT '',
    message_id TEXT NOT NULL DEFAULT '',
    sender_name TEXT NOT NULL DEFAULT '',
    sender_id TEXT NOT NULL DEFAULT '',
    sender_type TEXT NOT NULL DEFAULT '',
    sender_email TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    msg_type TEXT NOT NULL DEFAULT 'text',
    attachments_json TEXT NOT NULL DEFAULT '[]',
    link TEXT NOT NULL DEFAULT '',
    sent_at TEXT NOT NULL DEFAULT '',
    received_ts REAL NOT NULL DEFAULT 0,
    acked INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    starred INTEGER NOT NULL DEFAULT 0,
    watcher_done INTEGER NOT NULL DEFAULT 0,
    triage TEXT NOT NULL DEFAULT '',
    watcher_note TEXT NOT NULL DEFAULT '',
    bot_reply_text TEXT NOT NULL DEFAULT '',
    watcher_reason TEXT NOT NULL DEFAULT '',
    task_summary TEXT NOT NULL DEFAULT '',
    linked_conversation_id TEXT NOT NULL DEFAULT '',
    todo_added INTEGER NOT NULL DEFAULT 0,
    todo_done INTEGER NOT NULL DEFAULT 0,
    todo_done_ts REAL NOT NULL DEFAULT 0,
    todo_note TEXT NOT NULL DEFAULT '',
    via TEXT NOT NULL DEFAULT '',
    raw_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_messages_received_ts ON messages(received_ts DESC);
CREATE INDEX IF NOT EXISTS idx_messages_acked_archived ON messages(acked, archived, received_ts DESC);
CREATE INDEX IF NOT EXISTS idx_messages_source ON messages(source, received_ts DESC);
CREATE INDEX IF NOT EXISTS idx_messages_channel ON messages(channel, received_ts DESC);

CREATE TABLE IF NOT EXISTS replies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_uid TEXT NOT NULL,
    identity TEXT NOT NULL DEFAULT 'user',
    sender_label TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    sent_at TEXT NOT NULL DEFAULT '',
    sent_ts REAL NOT NULL DEFAULT 0,
    external_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'sent',
    error TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_replies_parent ON replies(parent_uid, sent_ts ASC);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_uid TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT '',
    sender_name TEXT NOT NULL DEFAULT '',
    original_text TEXT NOT NULL DEFAULT '',
    bot_reply_text TEXT NOT NULL DEFAULT '',
    triage TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'reply_quality',
    expected TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL DEFAULT '',
    created_ts REAL NOT NULL DEFAULT 0,
    resolved_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_feedback_status ON feedback(status, created_ts DESC);
"""


# 建表之后才加的列。老库里没有，init_db 每次启动时补上。
_ADDED_COLUMNS = {
    "todo_done": "INTEGER NOT NULL DEFAULT 0",
    "todo_done_ts": "REAL NOT NULL DEFAULT 0",
    "todo_note": "TEXT NOT NULL DEFAULT ''",
    # 助手给待办起的短标题；判成「可能与你有关」时写的一句理由
    "task_title": "TEXT NOT NULL DEFAULT ''",
    "maybe_note": "TEXT NOT NULL DEFAULT ''",
}

# 助手经手的事。回消息、记待办这些能从 messages 表里看出来，不用写这张表；
# 这张表收的是别的事（跑了一次定时采集、整理了日结、替主人办了件别的），由助手自己通过接口登记。
ACTIONS_SQL = """
CREATE TABLE IF NOT EXISTS assistant_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT 'other',
    title TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    ref_uid TEXT NOT NULL DEFAULT '',
    link TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_actions_ts ON assistant_actions(ts DESC);
"""


def _ensure_columns(conn: sqlite3.Connection) -> None:
    have = {r["name"] for r in conn.execute("PRAGMA table_info(messages)")}
    for name, ddl in _ADDED_COLUMNS.items():
        if name not in have:
            with contextlib.suppress(sqlite3.OperationalError):
                conn.execute(f"ALTER TABLE messages ADD COLUMN {name} {ddl}")


def init_db(db_path: Path = DB_PATH) -> None:
    conn = connect_db(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.executescript(ACTIONS_SQL)
        _ensure_columns(conn)
        with contextlib.suppress(OSError):
            os.chmod(db_path, 0o600)
        migrate_legacy_jsonl_if_needed(conn)
    finally:
        conn.close()


def _extract_message_id(item: dict[str, Any]) -> str:
    explicit = str(item.get("message_id") or "").strip()
    if explicit:
        return explicit
    uid = str(item.get("uid") or "")
    if ":" in uid:
        return uid.split(":", 1)[1]
    return uid


def _extract_sender_email(item: dict[str, Any]) -> str:
    explicit = str(item.get("sender_email") or "").strip()
    if explicit:
        return explicit
    sid = str(item.get("sender_id") or "").strip()
    if "@" in sid:
        return sid
    return ""


def _infer_account(item: dict[str, Any]) -> str:
    acc = str(item.get("account") or "").strip()
    if acc:
        return acc
    src = str(item.get("source") or "")
    if src == "agently_mail":
        return "agent.qq.com"
    if src == "lark":
        return "feishu"
    return str(item.get("channel") or "")


_LARK_IMG_RE = re.compile(
    r"(?:\[Image:\s*(img_[A-Za-z0-9_-]+)\]|!\[[^\]]*\]\((img_[A-Za-z0-9_-]+)\))"
)


def _extract_lark_images(content: str, message_id: str) -> list[dict[str, str]]:
    if not content or not message_id:
        return []
    seen: set[str] = set()
    imgs: list[dict[str, str]] = []
    for m in _LARK_IMG_RE.finditer(content):
        key = m.group(1) or m.group(2) or ""
        if key and key not in seen:
            seen.add(key)
            imgs.append({"file_key": key, "message_id": message_id})
    return imgs


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    try:
        d["attachments"] = json.loads(d.pop("attachments_json", "[]") or "[]")
    except json.JSONDecodeError:
        d["attachments"] = []
    d.pop("raw_json", None)
    d["acked"] = bool(d.get("acked"))
    d["archived"] = bool(d.get("archived"))
    d["starred"] = bool(d.get("starred"))
    d["watcher_done"] = bool(d.get("watcher_done"))
    d["todo_added"] = bool(d.get("todo_added"))
    if d.get("source") == "lark":
        d["images"] = _extract_lark_images(str(d.get("content") or ""), str(d.get("message_id") or ""))
    else:
        d["images"] = []
    return d


def upsert_message(item: dict[str, Any], conn: sqlite3.Connection | None = None) -> bool:
    """Insert a new message or merge watcher/status fields if uid already exists.

    Returns True if a brand new row was inserted.
    """
    uid = str(item.get("uid") or "").strip()
    if not uid:
        return False

    own_conn = conn is None
    if own_conn:
        init_db()
        conn = connect_db()
    assert conn is not None

    try:
        existing = conn.execute("SELECT uid FROM messages WHERE uid = ?", (uid,)).fetchone()
        atts = item.get("attachments")
        if not isinstance(atts, list):
            atts = []
        raw_str = json.dumps(item, ensure_ascii=False)
        received_ts = float(item.get("received_ts") or time.time())

        if existing is None:
            conn.execute(
                """
                INSERT INTO messages (
                    uid, source, account, channel, chat_id, message_id,
                    sender_name, sender_id, sender_type, sender_email,
                    subject, content, msg_type, attachments_json, link,
                    sent_at, received_ts, acked, archived, starred,
                    watcher_done, triage, watcher_note, bot_reply_text,
                    watcher_reason, task_summary, linked_conversation_id,
                    todo_added, via, raw_json
                ) VALUES (
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?
                )
                """,
                (
                    uid,
                    str(item.get("source") or "lark"),
                    _infer_account(item),
                    str(item.get("channel") or ""),
                    str(item.get("chat_id") or ""),
                    _extract_message_id(item),
                    str(item.get("sender_name") or ""),
                    str(item.get("sender_id") or ""),
                    str(item.get("sender_type") or ""),
                    _extract_sender_email(item),
                    str(item.get("subject") or ""),
                    str(item.get("content") or ""),
                    str(item.get("msg_type") or "text"),
                    json.dumps(atts, ensure_ascii=False),
                    str(item.get("link") or ""),
                    str(item.get("sent_at") or now_str()),
                    received_ts,
                    1 if item.get("acked") else 0,
                    1 if item.get("archived") else 0,
                    1 if item.get("starred") else 0,
                    1 if item.get("watcher_done") else 0,
                    str(item.get("triage") or ""),
                    str(item.get("watcher_note") or ""),
                    str(item.get("bot_reply_text") or ""),
                    str(item.get("watcher_reason") or ""),
                    str(item.get("task_summary") or ""),
                    str(item.get("linked_conversation_id") or ""),
                    1 if item.get("todo_added") else 0,
                    str(item.get("via") or ""),
                    raw_str,
                ),
            )
            return True

        # Existing record: merge non-empty triage/watcher/status updates without clobbering user actions
        updates: list[str] = []
        params: list[Any] = []
        for field in (
            "triage",
            "watcher_note",
            "bot_reply_text",
            "watcher_reason",
            "task_summary",
            "linked_conversation_id",
        ):
            val = str(item.get(field) or "").strip()
            if val:
                updates.append(f"{field} = ?")
                params.append(val)
        if item.get("watcher_done"):
            updates.append("watcher_done = 1")
        if item.get("todo_added"):
            updates.append("todo_added = 1")
        if updates:
            params.append(uid)
            conn.execute(f"UPDATE messages SET {', '.join(updates)} WHERE uid = ?", params)
        return False
    finally:
        if own_conn:
            conn.close()


def upsert_messages(items: list[dict[str, Any]]) -> int:
    if not items:
        return 0
    init_db()
    conn = connect_db()
    added = 0
    try:
        conn.execute("BEGIN")
        for it in items:
            if upsert_message(it, conn=conn):
                added += 1
        conn.execute("COMMIT")
        return added
    except Exception:
        with contextlib.suppress(sqlite3.Error):
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def migrate_legacy_jsonl_if_needed(conn: sqlite3.Connection) -> int:
    if not LEGACY_JSONL_PATH.is_file():
        return 0
    row = conn.execute("SELECT value FROM meta WHERE key = 'legacy_jsonl_migrated_mtime'").fetchone()
    mtime_str = str(int(LEGACY_JSONL_PATH.stat().st_mtime))
    if row and row["value"] == mtime_str:
        return 0

    inserted = 0
    try:
        conn.execute("BEGIN")
        with LEGACY_JSONL_PATH.open("r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and obj.get("uid"):
                    if upsert_message(obj, conn=conn):
                        inserted += 1
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('legacy_jsonl_migrated_mtime', ?)",
            (mtime_str,),
        )
        conn.execute("COMMIT")
    except Exception:
        with contextlib.suppress(sqlite3.Error):
            conn.execute("ROLLBACK")
    return inserted


def update_watcher_outcomes(outcomes: dict[str, dict[str, Any]]) -> None:
    if not outcomes:
        return
    init_db()
    conn = connect_db()
    try:
        conn.execute("BEGIN")
        for uid, data in outcomes.items():
            conn.execute(
                """
                UPDATE messages
                SET watcher_done = ?,
                    triage = ?,
                    watcher_note = ?,
                    bot_reply_text = CASE WHEN ? != '' THEN ? ELSE bot_reply_text END,
                    watcher_reason = CASE WHEN ? != '' THEN ? ELSE watcher_reason END,
                    task_summary = CASE WHEN ? != '' THEN ? ELSE task_summary END,
                    acked = CASE WHEN ? = 1 THEN 1 ELSE acked END,
                    todo_added = CASE WHEN ? = 1 THEN 1 ELSE todo_added END
                WHERE uid = ?
                """,
                (
                    1 if data.get("watcher_done") else 0,
                    str(data.get("triage") or ""),
                    str(data.get("watcher_note") or ""),
                    str(data.get("bot_reply_text") or ""),
                    str(data.get("bot_reply_text") or ""),
                    str(data.get("watcher_reason") or ""),
                    str(data.get("watcher_reason") or ""),
                    str(data.get("task_summary") or ""),
                    str(data.get("task_summary") or ""),
                    1 if data.get("acked") else 0,
                    1 if data.get("todo_added") else 0,
                    uid,
                ),
            )
            for col in ("task_title", "maybe_note"):
                val = str(data.get(col) or "").strip()
                if val:
                    conn.execute(f"UPDATE messages SET {col} = ? WHERE uid = ?", (val, uid))
            bot_reply = str(data.get("bot_reply_text") or "").strip()
            if bot_reply:
                exists_reply = conn.execute(
                    "SELECT id FROM replies WHERE parent_uid = ? AND identity = 'bot' AND body = ?",
                    (uid, bot_reply),
                ).fetchone()
                if not exists_reply:
                    conn.execute(
                        """
                        INSERT INTO replies (parent_uid, identity, sender_label, body, sent_at, sent_ts, status)
                        VALUES (?, 'bot', '助手（自动值守）', ?, ?, ?, 'sent')
                        """,
                        (uid, bot_reply, now_str(), time.time()),
                    )
        conn.execute("COMMIT")
    except Exception:
        with contextlib.suppress(sqlite3.Error):
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def add_reply_record(
    parent_uid: str,
    identity: str,
    sender_label: str,
    body: str,
    external_id: str = "",
    status: str = "sent",
    error: str = "",
    mark_acked: bool = True,
) -> dict[str, Any]:
    init_db()
    conn = connect_db()
    ts = time.time()
    ts_str = now_str()
    try:
        conn.execute("BEGIN")
        cur = conn.execute(
            """
            INSERT INTO replies (parent_uid, identity, sender_label, body, sent_at, sent_ts, external_id, status, error)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (parent_uid, identity, sender_label, body, ts_str, ts, external_id, status, error),
        )
        if mark_acked and status == "sent":
            conn.execute("UPDATE messages SET acked = 1 WHERE uid = ?", (parent_uid,))
        conn.execute("COMMIT")
        return {
            "id": cur.lastrowid,
            "parent_uid": parent_uid,
            "identity": identity,
            "sender_label": sender_label,
            "body": body,
            "sent_at": ts_str,
            "sent_ts": ts,
            "external_id": external_id,
            "status": status,
            "error": error,
        }
    except Exception:
        with contextlib.suppress(sqlite3.Error):
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def set_acked(uids: list[str] | None = None, ack_all: bool = False, acked: bool = True) -> int:
    init_db()
    conn = connect_db()
    val = 1 if acked else 0
    try:
        if ack_all:
            cur = conn.execute("UPDATE messages SET acked = ? WHERE acked != ? AND archived = 0", (val, val))
            return cur.rowcount
        clean = [u for u in (uids or []) if u]
        if not clean:
            return 0
        placeholders = ",".join("?" for _ in clean)
        cur = conn.execute(f"UPDATE messages SET acked = ? WHERE uid IN ({placeholders})", [val, *clean])
        return cur.rowcount
    finally:
        conn.close()


def set_archived(uids: list[str], archived: bool = True) -> int:
    init_db()
    clean = [u for u in uids if u]
    if not clean:
        return 0
    conn = connect_db()
    val = 1 if archived else 0
    try:
        placeholders = ",".join("?" for _ in clean)
        cur = conn.execute(
            f"UPDATE messages SET archived = ?, acked = CASE WHEN ? = 1 THEN 1 ELSE acked END WHERE uid IN ({placeholders})",
            [val, val, *clean],
        )
        return cur.rowcount
    finally:
        conn.close()


def link_conversation(uids: list[str], conversation_id: str) -> int:
    init_db()
    clean = [u for u in uids if u]
    if not clean or not conversation_id:
        return 0
    conn = connect_db()
    try:
        placeholders = ",".join("?" for _ in clean)
        cur = conn.execute(
            f"UPDATE messages SET linked_conversation_id = ?, acked = 1 WHERE uid IN ({placeholders})",
            [conversation_id, *clean],
        )
        return cur.rowcount
    finally:
        conn.close()


def mark_todo_added(uids: list[str], note: str = "") -> int:
    """note 是手动记待办时另起的标题（比如整段对话记成一件事），不传就用消息原文。"""
    init_db()
    clean = [u for u in uids if u]
    if not clean:
        return 0
    conn = connect_db()
    try:
        placeholders = ",".join("?" for _ in clean)
        cur = conn.execute(
            f"UPDATE messages SET todo_added = 1, todo_note = CASE WHEN ? != '' THEN ? ELSE todo_note END WHERE uid IN ({placeholders})",
            [note, note, *clean],
        )
        return cur.rowcount
    finally:
        conn.close()


def set_todo_done(uids: list[str], done: bool = True) -> int:
    """把消息对应的待办标成已完成或改回未完成。"""
    init_db()
    clean = [u for u in uids if u]
    if not clean:
        return 0
    conn = connect_db()
    try:
        placeholders = ",".join("?" for _ in clean)
        cur = conn.execute(
            f"UPDATE messages SET todo_done = ?, todo_done_ts = ? WHERE uid IN ({placeholders})",
            [1 if done else 0, time.time() if done else 0, *clean],
        )
        return cur.rowcount
    finally:
        conn.close()


def get_counts(conn: sqlite3.Connection | None = None) -> dict[str, int]:
    own = conn is None
    if own:
        init_db()
        conn = connect_db()
    assert conn is not None
    try:
        row = conn.execute(
            """
            SELECT
                SUM(CASE WHEN archived = 0 THEN 1 ELSE 0 END) AS total_active,
                SUM(CASE WHEN archived = 0 AND acked = 0 THEN 1 ELSE 0 END) AS unread,
                SUM(CASE WHEN archived = 0 AND acked = 0 AND source = 'lark' THEN 1 ELSE 0 END) AS unread_lark,
                SUM(CASE WHEN archived = 0 AND acked = 0 AND source != 'lark' THEN 1 ELSE 0 END) AS unread_mail,
                SUM(CASE WHEN archived = 0 AND (triage IN ('auto_replied', 'replied_and_task_logged') OR bot_reply_text != '') THEN 1 ELSE 0 END) AS bot_replied,
                SUM(CASE WHEN archived = 0 AND (triage IN ('task_logged', 'replied_and_task_logged') OR todo_added = 1) THEN 1 ELSE 0 END) AS tasks,
                SUM(CASE WHEN archived = 0 AND todo_done = 0 AND (task_summary != '' OR todo_added = 1 OR triage IN ('task_logged', 'replied_and_task_logged')) THEN 1 ELSE 0 END) AS todos_open,
                SUM(CASE WHEN archived = 0 AND source != 'lark' THEN 1 ELSE 0 END) AS mail_total,
                SUM(CASE WHEN archived = 1 THEN 1 ELSE 0 END) AS archived
            FROM messages
            """
        ).fetchone()
        return {k: int(row[k] or 0) for k in row.keys()} if row else {}
    finally:
        if own:
            conn.close()


def query_messages(
    filter_mode: str = "unread",
    search: str = "",
    limit: int = 80,
    offset: int = 0,
) -> dict[str, Any]:
    init_db()
    conn = connect_db()
    try:
        where: list[str] = []
        params: list[Any] = []

        if filter_mode == "archived":
            where.append("archived = 1")
        else:
            where.append("archived = 0")
            if filter_mode == "unread":
                where.append("acked = 0")
            elif filter_mode == "replied":
                where.append("(triage IN ('auto_replied', 'replied_and_task_logged') OR bot_reply_text != '')")
            elif filter_mode == "tasks":
                where.append("(triage IN ('task_logged', 'replied_and_task_logged') OR todo_added = 1)")
            elif filter_mode == "mail":
                where.append("source != 'lark'")
            elif filter_mode == "lark":
                where.append("source = 'lark'")
            # filter_mode == "all": no extra clause

        q = search.strip()
        if q:
            like = f"%{q}%"
            where.append(
                "(sender_name LIKE ? OR channel LIKE ? OR subject LIKE ? OR content LIKE ? OR watcher_note LIKE ?)"
            )
            params.extend([like, like, like, like, like])

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        sql = f"""
            SELECT * FROM messages
            {where_sql}
            ORDER BY received_ts DESC
            LIMIT ? OFFSET ?
        """
        rows = conn.execute(sql, [*params, max(1, min(limit, 300)), max(0, offset)]).fetchall()
        items = [_row_to_dict(r) for r in rows]

        # Attach reply count per message
        if items:
            uids = [it["uid"] for it in items]
            ph = ",".join("?" for _ in uids)
            rep_rows = conn.execute(
                f"SELECT parent_uid, COUNT(*) AS cnt FROM replies WHERE parent_uid IN ({ph}) GROUP BY parent_uid",
                uids,
            ).fetchall()
            rep_map = {r["parent_uid"]: int(r["cnt"]) for r in rep_rows}
            for it in items:
                it["reply_count"] = rep_map.get(it["uid"], 0)

        counts = get_counts(conn)
        return {"items": items, "counts": counts}
    finally:
        conn.close()


def get_message_detail(uid: str) -> dict[str, Any] | None:
    init_db()
    conn = connect_db()
    try:
        row = conn.execute("SELECT * FROM messages WHERE uid = ?", (uid,)).fetchone()
        if not row:
            return None
        msg = _row_to_dict(row)
        rep_rows = conn.execute(
            "SELECT * FROM replies WHERE parent_uid = ? ORDER BY sent_ts ASC",
            (uid,),
        ).fetchall()
        msg["replies"] = [dict(r) for r in rep_rows]

        # Load recent sibling context only for Feishu chats/DMs
        if msg.get("source") == "lark":
            ctx_rows = conn.execute(
                """
                SELECT uid, sender_name, content, sent_at, received_ts, triage, watcher_note
                FROM messages
                WHERE channel = ? AND uid != ? AND received_ts <= ? AND received_ts >= ?
                ORDER BY received_ts DESC
                LIMIT 4
                """,
                (msg["channel"], uid, float(msg["received_ts"]) + 60, float(msg["received_ts"]) - 6 * 3600),
            ).fetchall()
            msg["channel_context"] = [dict(r) for r in reversed(ctx_rows)]
        else:
            msg["channel_context"] = []
        return msg
    finally:
        conn.close()


def get_messages_by_uids(uids: list[str]) -> list[dict[str, Any]]:
    init_db()
    clean = [u for u in uids if u]
    if not clean:
        return []
    conn = connect_db()
    try:
        ph = ",".join("?" for _ in clean)
        rows = conn.execute(
            f"SELECT * FROM messages WHERE uid IN ({ph}) ORDER BY received_ts ASC",
            clean,
        ).fetchall()
        return [_row_to_dict(r) for r in rows]
    finally:
        conn.close()


def add_feedback(
    message_uid: str,
    kind: str,
    expected: str,
    channel: str = "",
    sender_name: str = "",
    original_text: str = "",
    bot_reply_text: str = "",
    triage: str = "",
) -> dict[str, Any]:
    init_db()
    conn = connect_db()
    ts = time.time()
    ts_str = now_str()
    try:
        cur = conn.execute(
            """
            INSERT INTO feedback (
                message_uid, channel, sender_name, original_text, bot_reply_text,
                triage, kind, expected, status, created_at, created_ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)
            """,
            (
                message_uid,
                channel,
                sender_name,
                original_text[:2000],
                bot_reply_text[:1000],
                triage,
                kind,
                expected.strip()[:1000],
                ts_str,
                ts,
            ),
        )
        return {
            "id": cur.lastrowid,
            "message_uid": message_uid,
            "channel": channel,
            "sender_name": sender_name,
            "original_text": original_text[:2000],
            "bot_reply_text": bot_reply_text[:1000],
            "triage": triage,
            "kind": kind,
            "expected": expected.strip()[:1000],
            "status": "open",
            "created_at": ts_str,
            "created_ts": ts,
        }
    finally:
        conn.close()


def list_feedback(status: str = "open", limit: int = 50) -> list[dict[str, Any]]:
    init_db()
    conn = connect_db()
    try:
        if status == "all":
            rows = conn.execute(
                "SELECT * FROM feedback ORDER BY created_ts DESC LIMIT ?",
                (max(1, min(limit, 200)),),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM feedback WHERE status = ? ORDER BY created_ts DESC LIMIT ?",
                (status, max(1, min(limit, 200))),
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def resolve_feedback(feedback_id: int, status: str = "resolved") -> bool:
    init_db()
    conn = connect_db()
    try:
        cur = conn.execute(
            "UPDATE feedback SET status = ?, resolved_at = ? WHERE id = ?",
            (status, now_str() if status == "resolved" else "", int(feedback_id)),
        )
        return cur.rowcount > 0
    finally:
        conn.close()


def set_triage(uids: list[str], triage: str, maybe_note: str = "") -> int:
    """改一批消息的判定结果。界面上把「可能与你有关」标成不用管，或者日结时把一条消息标成可能有关，都走这里。"""
    clean = [str(u) for u in uids if str(u).strip()]
    if not clean:
        return 0
    init_db()
    conn = connect_db()
    try:
        marks = ",".join("?" for _ in clean)
        cur = conn.execute(
            f"UPDATE messages SET triage = ?, watcher_done = 1, "
            f"maybe_note = CASE WHEN ? != '' THEN ? ELSE maybe_note END WHERE uid IN ({marks})",
            [triage, maybe_note, maybe_note, *clean],
        )
        conn.commit()
        return int(cur.rowcount or 0)
    finally:
        conn.close()


def add_action(kind: str, title: str, detail: str = "", source: str = "", ref_uid: str = "", link: str = "", ts: float | None = None) -> int:
    init_db()
    conn = connect_db()
    try:
        cur = conn.execute(
            "INSERT INTO assistant_actions (ts, kind, title, detail, source, ref_uid, link) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (float(ts or time.time()), kind[:40] or "other", title[:200], detail[:4000], source[:60], ref_uid[:200], link[:500]),
        )
        conn.commit()
        return int(cur.lastrowid or 0)
    finally:
        conn.close()


def list_actions(since_ts: float = 0, limit: int = 200) -> list[dict[str, Any]]:
    init_db()
    conn = connect_db()
    try:
        rows = conn.execute(
            "SELECT * FROM assistant_actions WHERE ts >= ? ORDER BY ts DESC LIMIT ?", (float(since_ts), int(limit))
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()
