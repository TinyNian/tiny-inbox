#!/usr/bin/env python3
"""信息来源适配器的登记表。

收件箱内核（存储、会话聚合、已读归档、待办、经手记录、界面）不认识具体平台，只和这里登记的来源打交道。
一个来源回答四件事：
  1. owns(source)        库里 messages.source 等于什么的行归它管
  2. thread_key(row)     这一行归到哪个会话，返回 (会话 id, 会话类型, 标题)
  3. thread_where(tid)   反过来，一个会话 id 对应哪些行，返回 (SQL 条件, 参数, 还要再按什么筛一遍)
  4. body(row, kind)     把正文转成界面认的结构：{"text": ..., "images": [...], 还可以带 file / video / card}
另外用 caps 声明它有什么能力：reply（能回复）、media（图片要代取）、avatar（有头像可查）、
watch（消息要过助手值守）。没声明的能力，界面上对应的入口不出现。

接新来源有两条路：
  - 只读的条目流（RSS、X、开放平台、定时采集的结果）：不用写代码，往 POST /api/ingest 投条目，
    或者用 `agent_inbox.py ingest`。第一次投的时候会自动登记成一个「条目流」来源。
  - 要回复、要代取图片的来源（比如 Telegram）：写一个 Source，用 register() 登记，
    采集脚本照 feishu_watcher.py / inbox_imap.py 的样子把消息写进 inbox_store.upsert_messages。
"""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import inbox_store

Row = Any  # sqlite3.Row 或 dict
ThreadKey = tuple[str, str, str]
ThreadWhere = tuple[str, list[Any], "str | None"]

SOURCES_SQL = """
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL DEFAULT '',
    created_ts REAL NOT NULL DEFAULT 0,
    last_ingest_ts REAL NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT ''
);
"""
SOURCE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,30}$")


@dataclass(frozen=True)
class Source:
    id: str
    label: str
    kinds: dict[str, str]  # 会话类型 -> 界面筛选栏上的名字
    owns: Callable[[str], bool]
    owns_thread: Callable[[str], bool]
    thread_key: Callable[[Row], ThreadKey]
    thread_where: Callable[[str], ThreadWhere]
    body: Callable[[Row, str], dict[str, Any]]
    caps: frozenset[str] = field(default_factory=frozenset)


_REGISTRY: list[Source] = []


def register(source: Source) -> None:
    """登记一个来源。先登记的先匹配，条目流来源排在最后兜底。"""
    _REGISTRY[:] = [s for s in _REGISTRY if s.id != source.id] + [source]


# ───────── 条目流：登记在 sources 表里的只读来源 ─────────

_feed_cache: tuple[float, dict[str, str]] = (0.0, {})


def feed_labels(force: bool = False) -> dict[str, str]:
    """sources 表里登记的条目流来源，id -> 名字。读得很频繁，缓存几秒。"""
    global _feed_cache
    if not force and time.time() - _feed_cache[0] < 5:
        return _feed_cache[1]
    conn = inbox_store.connect_db()
    try:
        conn.executescript(SOURCES_SQL)
        labels = {r["id"]: r["label"] or r["id"] for r in conn.execute("SELECT id, label FROM sources")}
    except sqlite3.Error:
        labels = {}
    finally:
        conn.close()
    _feed_cache = (time.time(), labels)
    return labels


def ensure_feed(source_id: str, label: str = "") -> None:
    if not SOURCE_ID_RE.match(source_id) or source_id in {s.id for s in _REGISTRY}:
        raise ValueError("来源 id 要用小写字母开头的英文短名（如 rss、x、telegram），且不能和内置来源重名")
    conn = inbox_store.connect_db()
    try:
        conn.executescript(SOURCES_SQL)
        # 库里已经有这个 source 的消息、又没登记成条目流，说明它是某个内置来源在用的名字（比如邮箱通道名），不能占
        known = conn.execute("SELECT 1 FROM sources WHERE id = ?", (source_id,)).fetchone()
        if not known and conn.execute("SELECT 1 FROM messages WHERE source = ? LIMIT 1", (source_id,)).fetchone():
            raise ValueError(f"来源 id「{source_id}」已经被现有消息占用，换一个名字")
        conn.execute(
            "INSERT INTO sources (id, label, created_ts, last_ingest_ts) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET last_ingest_ts = excluded.last_ingest_ts, "
            "label = CASE WHEN excluded.label != '' THEN excluded.label ELSE sources.label END",
            (source_id, label[:40], time.time(), time.time()),
        )
        conn.commit()
    finally:
        conn.close()
    feed_labels(force=True)


def _feed_thread_key(row: Row) -> ThreadKey:
    src = row["source"]
    ch = (row["channel"] or "").strip() or feed_labels().get(src, src)
    return f"feed:{src}:{ch}", "feed", ch


def _feed_thread_where(tid: str) -> ThreadWhere:
    src, _, ch = tid[5:].partition(":")
    if ch == feed_labels().get(src, src):
        return "source = ? AND (channel = ? OR channel = '')", [src, ch], None
    return "source = ? AND channel = ?", [src, ch], None


FEED = Source(
    id="feed",
    label="订阅",
    kinds={"feed": "订阅"},
    owns=lambda src: src in feed_labels(),
    owns_thread=lambda tid: tid.startswith("feed:"),
    thread_key=_feed_thread_key,
    thread_where=_feed_thread_where,
    body=lambda row, kind: {"text": row["content"] or "", "images": []},
)


def _all() -> list[Source]:
    return [*_REGISTRY, FEED]


def for_row(row: Row) -> Source:
    src = row["source"]
    feed_first = FEED.owns(src)
    for s in ([FEED] if feed_first else []) + _REGISTRY:
        if s.owns(src):
            return s
    return _REGISTRY[-1] if _REGISTRY else FEED


def for_thread(tid: str) -> Source | None:
    return next((s for s in _all() if s.owns_thread(tid)), None)


def listing() -> list[dict[str, Any]]:
    """给界面和接入方看的来源清单。"""
    out = [
        {"id": s.id, "label": s.label, "kinds": s.kinds, "caps": sorted(s.caps), "builtin": True}
        for s in _REGISTRY
    ]
    for sid, label in feed_labels().items():
        out.append({"id": sid, "label": label, "kinds": {"feed": "订阅"}, "caps": [], "builtin": False})
    return out


def kind_labels() -> dict[str, str]:
    labels: dict[str, str] = {}
    for s in _all():
        labels.update(s.kinds)
    return labels


def ingest(source_id: str, items: list[dict[str, Any]], label: str = "") -> dict[str, Any]:
    """往一个条目流来源里投条目。每条认这些字段，只有 id 和 text（或 title）必填：
    id（来源内唯一，重复投不会重复入库）、channel（归到哪个会话，比如订阅源或账号名）、title、text、
    url、author、ts（Unix 秒）。"""
    ensure_feed(source_id, label)
    default_channel = feed_labels().get(source_id, source_id)
    recs = []
    for it in items[:500]:
        if not isinstance(it, dict):
            continue
        iid = str(it.get("id") or it.get("url") or "").strip()
        text = str(it.get("text") or "").strip()
        title = str(it.get("title") or "").strip()
        if not iid or not (text or title):
            continue
        ts = float(it.get("ts") or time.time())
        url = str(it.get("url") or "").strip()
        recs.append(
            {
                "uid": f"{source_id}:{iid}"[:240],
                "source": source_id,
                "account": source_id,
                "channel": str(it.get("channel") or default_channel)[:80],
                "message_id": iid[:200],
                "sender_name": str(it.get("author") or it.get("channel") or default_channel)[:80],
                "subject": title[:300],
                "content": (text + (f"\n\n{url}" if url and url not in text else ""))[:20000],
                "msg_type": "text",
                "link": url[:1000],
                "sent_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)),
                "received_ts": ts,
                "watcher_done": True,
                "acked": False,
            }
        )
    added = inbox_store.upsert_messages(recs)
    return {"ok": True, "source": source_id, "received": len(recs), "added": added}
