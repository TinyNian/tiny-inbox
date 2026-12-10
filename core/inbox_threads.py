#!/usr/bin/env python3
"""会话聚类与「今天」简报。

inbox_store 按条存消息，这里把它们聚成会话给界面用：飞书群按 chat_id 聚成
一个群会话，飞书私聊按 chat_id 聚成一个私聊会话，邮件按账号加归一化后的主题
聚成一个邮件线程。这个模块只读数据库，写操作仍然走 inbox_store。
"""

from __future__ import annotations

import bisect
import json
import os
import re
import sqlite3
import time
from collections import Counter
from datetime import datetime
from typing import Any

import inbox_digest
import inbox_profile
import inbox_sources
import inbox_store

TIMEZONE = inbox_store.TIMEZONE
CONFIG_PATH = inbox_store.INBOX_DIR / "config.json"
DEFAULT_SELF_IDS: tuple[str, ...] = ()
PAGE_SIZE = 60
MAX_PAGE = 300
MAIL_BODY_MAX = 6000
BIN_MINUTES = 20

COLS = (
    "uid, source, account, channel, chat_id, message_id, sender_name, sender_id, sender_type, "
    "sender_email, subject, content, msg_type, attachments_json, sent_at, received_ts, acked, archived, "
    "triage, watcher_note, bot_reply_text, watcher_reason, task_summary, linked_conversation_id, "
    "todo_added, todo_done, todo_done_ts, todo_note, task_title, maybe_note, link"
)
TASK_TRIAGE = {"task_logged", "replied_and_task_logged"}
TASK_SQL = "(task_summary != '' OR todo_added = 1 OR triage IN ('task_logged', 'replied_and_task_logged'))"
REPLIED_TRIAGE = {"auto_replied", "replied_and_task_logged"}
MAYBE_TRIAGE = "maybe_related"
# 按「一封一封」排版的会话类型：邮件和条目流。其余按对话气泡排
DOC_KINDS = {"mail", "feed"}
_TAG_RE = re.compile(r"</?(?:p|br|div|span|b|i|u|a|at|strong|em)\b[^>]*>", re.I)


def _snip(text: str, limit: int) -> str:
    return inbox_digest._clean_snippet(_TAG_RE.sub(" ", text or ""), limit)
# 没有逐条交给模型的几种情况，在「经手」里只报数量
SKIP_LABELS = {
    "ignored": "看过，不用管",
    "prefilter_ignored": "按规则直接略过",
    "noise_skipped": "系统消息和自己发的",
    "stale_skipped": "太旧没有处理",
    "unjudged": "群里没有提到你，留到日结再看",
    "dismissed": "你标了不用管",
}
_NOTE_PREFIX_RE = re.compile(r"^(?:助手已回复并|已)记入《飞书待办暂存清单》[:：]\s*")

_IMG_KEY_RE = re.compile(r"img_v3_[0-9a-zA-Z_\-]+")
_POST_IMG_RE = re.compile(r"!\[[^\]]*\]\((img_[0-9a-zA-Z_\-]+)\)\n?")
_SUBJECT_PREFIX_RE = re.compile(r"^\s*(?:re|fw|fwd|回复|答复|转发)\s*[:：]\s*", re.I)
_MENTION_ME_RE = re.compile("@(?:" + "|".join(re.escape(n) for n in inbox_profile.profile()["owner_mention_names"]) + ")", re.I)


def self_ids() -> set[str]:
    """助手自己在飞书里的应用 ID 和 open_id，用来认出哪些消息是助手发的。"""
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        cfg = {}
    ids = ((cfg.get("lark") or {}).get("self_bot_ids")) or DEFAULT_SELF_IDS
    return {str(x) for x in ids}


def profile() -> dict[str, Any]:
    """这份收件箱是谁的、助手叫什么，见 inbox_profile.py。界面称呼和交给助手的提示词都用这里的名字。"""
    return inbox_profile.profile()


def inbox_store_config() -> dict[str, Any]:
    return inbox_profile.load_config()


def assistant_avatar_key() -> str:
    for sid in sorted(self_ids()):
        if sid.startswith("cli_"):
            return f"bot:{sid}"
    return "bot:assistant"


def norm_subject(subject: str) -> str:
    s = subject or ""
    while True:
        nxt = _SUBJECT_PREFIX_RE.sub("", s)
        if nxt == s:
            break
        s = nxt
    return re.sub(r"\s+", " ", s).strip()


def is_task(row: sqlite3.Row) -> bool:
    return bool(row["task_summary"] or row["todo_added"] or row["triage"] in TASK_TRIAGE)


def task_text(row: sqlite3.Row) -> str:
    """助手记这条待办时写的摘要。早期的记录没有单独存摘要，只在值守备注里带着，从备注里取。"""
    if row["task_summary"]:
        return row["task_summary"]
    note = row["watcher_note"] or ""
    if row["triage"] in TASK_TRIAGE and _NOTE_PREFIX_RE.match(note):
        return _NOTE_PREFIX_RE.sub("", note).strip()
    return ""


def clean_sender(name: str) -> str:
    return re.sub(r"\s*<[^>]+>\s*$", "", name or "").strip() or "未知发件人"


def clean_mail_body(text: str) -> str:
    t = text or ""
    t = re.sub(r"\[image:[^\]]*\]", "", t)
    t = re.sub(r"<(https?://[^>\s]+)>", r"\1", t)
    t = re.sub(r"\n{3,}", "\n\n", t).strip()
    if len(t) > MAIL_BODY_MAX:
        t = t[:MAIL_BODY_MAX].rstrip() + "\n\n…"
    return t


def _attr(tag: str, name: str) -> str:
    m = re.search(rf'{name}="([^"]*)"', tag)
    return m.group(1) if m else ""


def parse_content(msg_type: str, content: str) -> dict[str, Any]:
    """把飞书原始内容拆成正文、图片、文件、视频、卡片。"""
    c = content or ""
    out: dict[str, Any] = {"text": c, "images": []}
    if msg_type == "image":
        out["images"] = _IMG_KEY_RE.findall(c)
        out["text"] = ""
    elif msg_type == "post":
        out["images"] = _POST_IMG_RE.findall(c)
        out["text"] = _POST_IMG_RE.sub("", c).strip()
    elif msg_type == "file":
        out["file"] = {"name": _attr(c, "name") or "文件"}
        out["text"] = ""
    elif msg_type == "media":
        out["video"] = {"name": _attr(c, "name") or "视频", "duration": _attr(c, "duration"), "cover": _attr(c, "cover_image_key")}
        out["text"] = ""
    elif msg_type == "interactive":
        m = re.match(r'\s*<card title="([^"]*)">\s*(.*?)\s*(?:</card>)?\s*$', c, re.S)
        if m:
            out["card"] = {"title": m.group(1), "body": m.group(2)}
            out["text"] = ""
    else:
        keys = [k for pair in inbox_store._LARK_IMG_RE.findall(c) for k in pair if k]
        if keys:
            out["images"] = list(dict.fromkeys(keys))
            out["text"] = inbox_store._LARK_IMG_RE.sub("", c).strip()
    return out


# ───────── 飞书、邮箱两个内置来源（适配器的形状见 inbox_sources.py） ─────────

def _lark_thread_key(row: sqlite3.Row | dict[str, Any]) -> tuple[str, str, str]:
    ch = row["channel"] or ""
    cid = row["chat_id"] or ch
    if ch.startswith("群聊:"):
        return f"lark:chat:{cid}", "group", ch[3:].strip() or "飞书群"
    return f"lark:dm:{cid}", "dm", ch.split(":", 1)[-1].strip() or "私聊"


def _lark_thread_where(tid: str) -> tuple[str, list[Any], str | None]:
    group = tid.startswith("lark:chat:")
    cid = tid.split(":", 2)[2]
    like = "LIKE" if group else "NOT LIKE"
    if cid.startswith("oc_"):
        return f"source = 'lark' AND channel {like} '群聊:%' AND chat_id = ?", [cid], None
    return f"source = 'lark' AND channel {like} '群聊:%' AND chat_id = '' AND channel = ?", [cid], None


def _mail_thread_key(row: sqlite3.Row | dict[str, Any]) -> tuple[str, str, str]:
    subj = norm_subject(row["subject"]) or "（无主题）"
    return f"mail:{row['account']}:{subj}", "mail", subj


def _mail_thread_where(tid: str) -> tuple[str, list[Any], str | None]:
    """邮件还要再按归一化主题筛一遍，第三项就是那个主题。"""
    account, _, subj = tid[5:].partition(":")
    feeds = sorted(inbox_sources.feed_labels())
    not_feed = f" AND source NOT IN ({','.join('?' for _ in feeds)})" if feeds else ""
    return f"source != 'lark'{not_feed} AND account = ?", [*feeds, account], subj


inbox_sources.register(
    inbox_sources.Source(
        id="lark",
        label="飞书",
        kinds={"group": "群聊", "dm": "私聊"},
        owns=lambda src: src == "lark",
        owns_thread=lambda tid: tid.startswith("lark:chat:") or tid.startswith("lark:dm:"),
        thread_key=_lark_thread_key,
        thread_where=_lark_thread_where,
        body=lambda row, kind: parse_content(row["msg_type"], row["content"]),
        caps=frozenset({"reply", "media", "avatar", "watch"}),
    )
)
# 邮箱排在内置来源的最后：库里 source 既不是 lark 也不是登记过的条目流的，都按邮件处理（和重构前一致）
inbox_sources.register(
    inbox_sources.Source(
        id="mail",
        label="邮箱",
        kinds={"mail": "邮件"},
        owns=lambda src: src != "lark" and src not in inbox_sources.feed_labels(),
        owns_thread=lambda tid: tid.startswith("mail:"),
        thread_key=_mail_thread_key,
        thread_where=_mail_thread_where,
        body=lambda row, kind: {"text": clean_mail_body(row["content"]), "images": []},
        caps=frozenset({"reply", "avatar"}),
    )
)


def thread_key(row: sqlite3.Row | dict[str, Any]) -> tuple[str, str, str]:
    """返回 (会话 id, 类型, 标题)。类型由来源决定：飞书是 group、dm，邮箱是 mail，条目流是 feed。"""
    return inbox_sources.for_row(row).thread_key(row)


def _thread_where(tid: str) -> tuple[str, list[Any], str | None]:
    """把会话 id 换回查询条件。第三项不为空时，还要再按它筛一遍（邮件的归一化主题）。"""
    src = inbox_sources.for_thread(tid)
    return src.thread_where(tid) if src else ("0", [], None)


def _name_map(conn: sqlite3.Connection) -> dict[str, str]:
    """同一个 open_id 在历史消息里昵称不一致，统一用最近一条消息里的名字；私聊频道名更可靠，优先用它。"""
    names: dict[str, str] = {}
    for r in conn.execute(
        "SELECT sender_id, sender_name, MAX(received_ts) FROM messages WHERE sender_id != '' GROUP BY sender_id"
    ):
        names[r["sender_id"]] = clean_sender(r["sender_name"])
    for r in conn.execute(
        "SELECT channel, sender_id, MAX(received_ts) FROM messages "
        "WHERE channel LIKE '私聊:%' AND sender_id LIKE 'ou_%' GROUP BY channel"
    ):
        names[r["sender_id"]] = r["channel"].split(":", 1)[1].strip()
    return names


def _sender(row: sqlite3.Row, kind: str, names: dict[str, str], selfs: set[str]) -> dict[str, str]:
    sid = row["sender_id"] or ""
    if kind in DOC_KINDS:
        addr = (row["sender_email"] or sid).lower()
        return {"id": addr, "name": clean_sender(row["sender_name"]), "kind": "mail", "avatar": f"mail:{addr}" if "@" in addr else ""}
    if row["msg_type"] == "system":
        who = "system"
    elif sid in selfs:
        who = "assistant"
    elif sid.startswith("cli_") or row["sender_type"] == "app":
        who = "bot"
    elif sid.startswith("ou_"):
        who = "user"
    else:
        who = "system"
    if who == "assistant":
        avatar = assistant_avatar_key()
    elif who == "user":
        avatar = f"user:{sid}"
    elif who == "bot" and sid:
        avatar = f"bot:{sid}"
    else:
        avatar = ""
    name = inbox_profile.profile()["assistant_name"] if who == "assistant" else (names.get(sid) or clean_sender(row["sender_name"]))
    return {"id": sid, "name": name, "kind": who, "avatar": avatar}


def _preview(body: dict[str, Any]) -> str:
    text = re.sub(r"[*`>#]", "", str(body.get("text") or ""))
    text = re.sub(r"\s+", " ", text).strip()
    if text:
        return text[:120]
    if body.get("images"):
        return "[图片]"
    if body.get("file"):
        return f"[文件] {body['file']['name']}"
    if body.get("video"):
        return f"[视频] {body['video']['name']}"
    if body.get("card"):
        return f"[卡片] {body['card']['title']}"
    return ""


def _body(row: sqlite3.Row, kind: str) -> dict[str, Any]:
    return inbox_sources.for_row(row).body(row, kind)


def _replies_for(conn: sqlite3.Connection, uids: list[str]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for i in range(0, len(uids), 400):
        part = uids[i : i + 400]
        ph = ",".join("?" for _ in part)
        for r in conn.execute(
            f"SELECT parent_uid, identity, body, sent_ts FROM replies WHERE status = 'sent' AND parent_uid IN ({ph}) ORDER BY sent_ts ASC",
            part,
        ):
            out.setdefault(r["parent_uid"], []).append({"identity": r["identity"], "text": r["body"], "ts": r["sent_ts"]})
    return out


def _message(
    row: sqlite3.Row,
    kind: str,
    names: dict[str, str],
    selfs: set[str],
    replies: dict[str, list[dict[str, Any]]],
    xn_texts: set[str],
) -> dict[str, Any]:
    body = _body(row, kind)
    item: dict[str, Any] = {
        "uid": row["uid"],
        "message_id": row["message_id"],
        "channel": row["channel"],
        "from": _sender(row, kind, names, selfs),
        "type": row["msg_type"],
        "ts": row["received_ts"],
        "unread": not row["acked"],
        **body,
    }
    if kind in DOC_KINDS:
        item["subject"] = row["subject"]
        item["link"] = row["link"] if "link" in row.keys() else ""
        try:
            atts = json.loads(row["attachments_json"] or "[]")
        except json.JSONDecodeError:
            atts = []
        item["attachments"] = [a if isinstance(a, str) else str((a or {}).get("name") or "附件") for a in atts]
    if _MENTION_ME_RE.search(row["content"] or ""):
        item["mentionsMe"] = True
    if row["triage"]:
        item["triage"] = row["triage"]
        item["reason"] = row["watcher_reason"]
    if is_task(row):
        task = task_text(row)
        if task:
            item["task"] = task
        item["todo"] = True
        item["todoDone"] = bool(row["todo_done"])
    if row["linked_conversation_id"]:
        item["linked"] = row["linked_conversation_id"]
    rs = replies.get(row["uid"], [])
    mine = [r for r in rs if r["identity"] == "user"]
    bot = [r for r in rs if r["identity"] == "bot"]
    if mine:
        item["myReplies"] = [{"text": r["text"], "ts": r["ts"]} for r in mine]
    bot_text = (bot[0]["text"] if bot else row["bot_reply_text"] or "").strip()
    if bot_text and bot_text not in xn_texts:
        item["botReply"] = {"text": bot_text, "ts": bot[0]["ts"] if bot else row["received_ts"] + 30}
    return item


def query_threads(search: str = "") -> dict[str, Any]:
    """会话列表：每个会话带未读数、最新一条的发言人和摘要、最新时间。"""
    inbox_store.init_db()
    conn = inbox_store.connect_db()
    try:
        rows = conn.execute(f"SELECT {COLS} FROM messages WHERE archived = 0 ORDER BY received_ts ASC, uid ASC").fetchall()
        names = _name_map(conn)
        selfs = self_ids()
        groups: dict[str, dict[str, Any]] = {}
        for r in rows:
            tid, kind, title = thread_key(r)
            g = groups.get(tid)
            if g is None:
                g = groups[tid] = {"id": tid, "kind": kind, "rows": [], "unread": 0, "tasks": 0}
            g["title"] = title
            g["rows"].append(r)
            g["unread"] += 0 if r["acked"] else 1
            if is_task(r) and not r["todo_done"]:
                g["tasks"] += 1

        replies = _replies_for(conn, [g["rows"][-1]["uid"] for g in groups.values()])
        q = (search or "").strip().lower()
        out: list[dict[str, Any]] = []
        for g in groups.values():
            trows = g.pop("rows")
            kind = g["kind"]
            last = trows[-1]
            who = _sender(last, kind, names, selfs)
            text = _preview(_body(last, kind))
            last_ts = float(last["received_ts"])
            last_sender, last_kind = who["name"], who["kind"]
            rs = replies.get(last["uid"], [])
            bot_text = next((r["text"] for r in rs if r["identity"] == "bot"), "") or (last["bot_reply_text"] or "").strip()
            if bot_text:
                last_sender, last_kind, text = inbox_profile.profile()["assistant_name"], "assistant", _preview({"text": bot_text})
            mine = [r for r in rs if r["identity"] == "user"]
            if mine:
                last_sender, last_kind, text = "你", "me", _preview({"text": mine[-1]["text"]})
                last_ts = max(last_ts, float(mine[-1]["ts"]))
            t: dict[str, Any] = {
                **g,
                "total": len(trows),
                "last_ts": last_ts,
                "last_uid": last["uid"],
                "last_sender": last_sender,
                "last_kind": last_kind,
                "preview": text,
            }
            if kind == "group":
                t["avatar"] = f"chat:{last['chat_id']}" if (last["chat_id"] or "").startswith("oc_") else ""
                t["members"] = len({r["sender_id"] for r in trows if (r["sender_id"] or "").startswith("ou_") and r["sender_id"] not in selfs})
            elif kind == "dm":
                other = next((r["sender_id"] for r in reversed(trows) if (r["sender_id"] or "").startswith("ou_") and r["sender_id"] not in selfs), "")
                t["avatar"] = f"user:{other}" if other else ""
                t["with_bot"] = (last["channel"] or "").startswith("私聊助手:")
            else:
                addr = (last["sender_email"] or last["sender_id"] or "").lower()
                t["avatar"] = f"mail:{addr}" if "@" in addr else ""
                t["account"] = last["account"]
                t["provider"] = "Gmail" if last["source"] == "gmail_agy" else (last["channel"] or "").split("·")[0].strip() or last["account"]
                t["from_name"] = who["name"]
                t["from_email"] = addr
            if q:
                hay = f"{t['title']} {t['preview']} {t.get('from_name', '')} {t.get('from_email', '')}".lower()
                if q not in hay and not any(
                    q in f"{r['sender_name']} {r['subject']} {r['content']}".lower() for r in trows
                ):
                    continue
            out.append(t)
        out.sort(key=lambda x: -x["last_ts"])
        return {
            "threads": out,
            "counts": inbox_store.get_counts(conn),
            "assistant_avatar": assistant_avatar_key(),
            "profile": profile(),
            # 筛选栏上要出现的会话类型：内置的群聊、私聊、邮件，加上已经有会话的其他类型
            "kinds": [
                {"id": k, "label": v}
                for k, v in inbox_sources.kind_labels().items()
                if k in {"group", "dm", "mail"} or any(t["kind"] == k for t in out)
            ],
            "now": time.time(),
        }
    finally:
        conn.close()


def thread_uids(tid: str, unread_only: bool = False, include_archived: bool = False) -> list[str]:
    """这个会话里的消息 uid，按时间从早到晚。按会话标已读、归档时用。"""
    where, params, subj = _thread_where(tid)
    inbox_store.init_db()
    conn = inbox_store.connect_db()
    try:
        extra = ("" if include_archived else " AND archived = 0") + (" AND acked = 0" if unread_only else "")
        rows = conn.execute(
            f"SELECT uid, subject FROM messages WHERE {where}{extra} ORDER BY received_ts ASC, uid ASC", params
        ).fetchall()
        if subj is not None:
            rows = [r for r in rows if (norm_subject(r["subject"]) or "（无主题）") == subj]
        return [r["uid"] for r in rows]
    finally:
        conn.close()


def get_thread(tid: str, limit: int = PAGE_SIZE, before_ts: float | None = None, around_uid: str = "") -> dict[str, Any] | None:
    """一个会话里按时间串起来的消息。默认取最近 limit 条；before_ts 取更早的一页；
    around_uid 保证那一条在返回的范围里（从待办、代回记录跳回原消息时用）。"""
    where, params, subj = _thread_where(tid)
    inbox_store.init_db()
    conn = inbox_store.connect_db()
    try:
        idx = conn.execute(
            f"SELECT uid, received_ts, subject FROM messages WHERE {where} ORDER BY received_ts ASC, uid ASC", params
        ).fetchall()
        if subj is not None:
            idx = [r for r in idx if (norm_subject(r["subject"]) or "（无主题）") == subj]
        if not idx:
            return None
        total = len(idx)
        is_mail = tid.startswith("mail:")
        limit = max(1, min(int(limit or PAGE_SIZE), MAX_PAGE))
        end = total
        if before_ts:
            end = bisect.bisect_left([float(r["received_ts"]) for r in idx], float(before_ts))
        start = 0 if is_mail else max(0, end - limit)
        if around_uid and not is_mail:
            pos = next((i for i, r in enumerate(idx) if r["uid"] == around_uid), -1)
            if pos >= 0 and pos < start:
                start = max(0, pos - 8)
                end = min(total, max(end, pos + 1), start + MAX_PAGE)
        uids = [r["uid"] for r in idx[start:end]]
        if not uids:
            return None
        ph = ",".join("?" for _ in uids)
        rows = conn.execute(
            f"SELECT {COLS} FROM messages WHERE uid IN ({ph}) ORDER BY received_ts ASC, uid ASC", uids
        ).fetchall()
        names = _name_map(conn)
        selfs = self_ids()
        replies = _replies_for(conn, uids)
        _, kind, title = thread_key(rows[-1])
        xn_texts = {(r["content"] or "").strip() for r in rows if r["sender_id"] in selfs}
        messages = [_message(r, kind, names, selfs, replies, xn_texts) for r in rows]

        last = rows[-1]
        t: dict[str, Any] = {
            "id": tid,
            "kind": kind,
            "title": title,
            "total": total,
            "older": start,
            "newer": total - end,
            "unread": sum(1 for r in rows if not r["acked"] and not r["archived"]),
            "messages": messages,
        }
        target = next(
            (m for m in reversed(messages) if m["from"]["kind"] in {"user", "bot", "mail"}),
            None,
        )
        t["reply_uid"] = target["uid"] if target else ""
        if kind == "group":
            t["avatar"] = f"chat:{last['chat_id']}" if (last["chat_id"] or "").startswith("oc_") else ""
            mrow = conn.execute(
                f"SELECT COUNT(DISTINCT sender_id) AS n FROM messages WHERE {where} AND sender_id LIKE 'ou_%'", params
            ).fetchone()
            t["members"] = max(0, int(mrow["n"] or 0) - sum(1 for s in selfs if s.startswith("ou_") and any(r["sender_id"] == s for r in rows)))
        elif kind == "dm":
            other = next((r["sender_id"] for r in reversed(rows) if (r["sender_id"] or "").startswith("ou_") and r["sender_id"] not in selfs), "")
            t["avatar"] = f"user:{other}" if other else ""
            t["with_bot"] = (last["channel"] or "").startswith("私聊助手:")
        else:
            addr = (last["sender_email"] or last["sender_id"] or "").lower()
            t["avatar"] = f"mail:{addr}" if "@" in addr else ""
            t["account"] = last["account"]
            t["provider"] = "Gmail" if last["source"] == "gmail_agy" else (last["channel"] or "").split("·")[0].strip() or last["account"]
            t["from_name"] = clean_sender(last["sender_name"])
            t["from_email"] = addr
        return t
    finally:
        conn.close()


def _todo_item(row: sqlite3.Row, names: dict[str, str], selfs: set[str]) -> dict[str, Any]:
    tid, kind, title = thread_key(row)
    body = _body(row, kind)
    cover_key = (body.get("video") or {}).get("cover") or next(iter(body.get("images") or []), "")
    return {
        "uid": row["uid"],
        "thread_id": tid,
        "kind": kind,
        "thread_title": title,
        "task": task_text(row),
        "title": row["task_title"] or "",
        "note": row["todo_note"] or "",
        "text": row["subject"] or _preview(body),
        "full": str(body.get("text") or "")[:1200],
        "sender": {k: v for k, v in _sender(row, kind, names, selfs).items() if k in {"name", "avatar"}},
        "ts": row["received_ts"],
        "by": "xn" if task_text(row) else "me",
        "done": bool(row["todo_done"]),
        "done_ts": row["todo_done_ts"],
        "cover": {"key": cover_key, "message_id": row["message_id"], "channel": row["channel"]} if cover_key else None,
    }


def build_today(period: str = "today") -> dict[str, Any]:
    """「今天」主页用的简报：这段时间里的助手待办、助手代回、消息来源和时间分布。"""
    digest = inbox_digest.build_digest(period=period)
    key = digest["period"]
    since_ts = inbox_digest._period_bounds(key)[0]

    conn = inbox_store.connect_db()
    try:
        rows = conn.execute(
            f"SELECT {COLS} FROM messages WHERE received_ts >= ? ORDER BY received_ts ASC, uid ASC", (since_ts,)
        ).fetchall()
        names = _name_map(conn)
        selfs = self_ids()

        todos = [_todo_item(r, names, selfs) for r in rows if is_task(r) and not r["archived"]]
        carry_total = int(
            conn.execute(
                f"SELECT COUNT(*) FROM messages WHERE received_ts < ? AND archived = 0 AND todo_done = 0 AND {TASK_SQL}",
                (since_ts,),
            ).fetchone()[0]
        )
        carry_rows = conn.execute(
            f"SELECT {COLS} FROM messages WHERE received_ts < ? AND archived = 0 AND todo_done = 0 AND {TASK_SQL} "
            "ORDER BY received_ts DESC LIMIT 60",
            (since_ts,),
        ).fetchall()
        carry = [_todo_item(r, names, selfs) for r in carry_rows]

        replied = [r for r in rows if r["bot_reply_text"] or r["triage"] in REPLIED_TRIAGE]
        replies = []
        for r in reversed(replied[-60:]):
            tid, kind, title = thread_key(r)
            who = _sender(r, kind, names, selfs)
            replies.append(
                {
                    "uid": r["uid"],
                    "thread_id": tid,
                    "thread_title": title,
                    "kind": kind,
                    "sender": {"name": who["name"], "avatar": who["avatar"]},
                    "ts": r["received_ts"],
                    "original": inbox_digest._clean_snippet(r["content"] or "", 60),
                    "reply": inbox_digest._clean_snippet(
                        re.sub(r"^助手已自动回复[:：]\s*", "", r["bot_reply_text"] or r["watcher_note"] or ""), 120
                    ),
                }
            )

        # 可能与你有关：助手拿不准要不要你处理的，等你自己扫一眼后转成待办或标成不用管
        maybe = []
        for r in rows:
            if r["triage"] != MAYBE_TRIAGE or r["archived"] or is_task(r):
                continue
            tid, kind, title = thread_key(r)
            who = _sender(r, kind, names, selfs)
            maybe.append(
                {
                    "uid": r["uid"],
                    "thread_id": tid,
                    "thread_title": title,
                    "kind": kind,
                    "sender": {"name": who["name"], "avatar": who["avatar"]},
                    "ts": r["received_ts"],
                    "text": _snip(r["subject"] or r["content"] or "", 80),
                    "full": str(r["content"] or "")[:1200],
                    "why": r["maybe_note"] or r["watcher_reason"] or "",
                }
            )

        # 助手这段时间经手的事，按时间倒着排：回了谁、记了哪件待办、哪条拿不准，加上它自己登记的别的事
        actions: list[dict[str, Any]] = []
        skipped: Counter[str] = Counter()
        for r in rows:
            triage = r["triage"] or ""
            replied_row = bool(r["bot_reply_text"]) or triage in REPLIED_TRIAGE
            task_row = bool(task_text(r))
            if not (replied_row or task_row or triage == MAYBE_TRIAGE):
                if triage in SKIP_LABELS:
                    skipped[triage] += 1
                continue
            tid, kind, title = thread_key(r)
            who = _sender(r, kind, names, selfs)
            did = []
            if replied_row:
                did.append("reply")
            if task_row:
                did.append("task")
            if triage == MAYBE_TRIAGE and not did:
                did.append("maybe")
            actions.append(
                {
                    "id": f"m:{r['uid']}",
                    "uid": r["uid"],
                    "thread_id": tid,
                    "thread_title": title,
                    "kind": kind,
                    "did": did,
                    "sender": {"name": who["name"], "avatar": who["avatar"]},
                    "ts": r["received_ts"],
                    "original": _snip(r["subject"] or r["content"] or "", 90),
                    "reply": _snip(
                        re.sub(r"^助手已自动回复[:：]\s*", "", r["bot_reply_text"] or ""), 400
                    )
                    if replied_row and r["bot_reply_text"]
                    else "",
                    "task": r["task_title"] or task_text(r),
                    "why": r["maybe_note"] or r["watcher_reason"] or "",
                }
            )
        for a in inbox_store.list_actions(since_ts):
            actions.append(
                {
                    "id": f"a:{a['id']}",
                    "uid": a["ref_uid"],
                    "thread_id": "",
                    "thread_title": a["source"],
                    "kind": "other",
                    "did": [a["kind"] or "other"],
                    "sender": None,
                    "ts": a["ts"],
                    "original": "",
                    "reply": "",
                    "task": "",
                    "title": a["title"],
                    "detail": a["detail"],
                    "link": a["link"],
                }
            )
        actions.sort(key=lambda x: x["ts"], reverse=True)

        counter: Counter[tuple[str, str, str]] = Counter()
        for r in rows:
            tid, kind, title = thread_key(r)
            if kind == "mail":
                counter[(f"mail:{r['account']}", "mail", r["account"] or "邮件")] += 1
            else:
                counter[(tid, kind, title)] += 1
        sources = [{"id": k[0], "kind": k[1], "name": k[2], "count": n} for k, n in counter.most_common(6)]

        bins = None
        if key == "today" and rows:
            mins = []
            for r in rows:
                d = datetime.fromtimestamp(float(r["received_ts"]), TIMEZONE)
                mins.append(d.hour * 60 + d.minute)
            start = min(9 * 60, (min(mins) // 60) * 60)
            end = max(21 * 60, min(24 * 60, (max(mins) // 60 + 1) * 60))
            counts = [0] * ((end - start) // BIN_MINUTES)
            for m in mins:
                counts[min(len(counts) - 1, (m - start) // BIN_MINUTES)] += 1
            bins = {"start_min": start, "end_min": end, "step_min": BIN_MINUTES, "counts": counts}
    finally:
        conn.close()

    return {
        "ok": True,
        "period": key,
        "label": digest["label"],
        "generated_at": digest["generated_at"],
        "since_ts": since_ts,
        "now": time.time(),
        "stats": digest["stats"],
        "todos": todos,
        "carry": carry,
        "carry_total": carry_total,
        "replies": replies,
        "replied_total": len(replied),
        "maybe": maybe,
        "actions": actions[:300],
        "actions_total": len(actions),
        "skipped": [{"key": k, "label": SKIP_LABELS[k], "count": n} for k, n in skipped.most_common()],
        "sources": sources,
        "bins": bins,
        "markdown": digest["markdown"],
        "assistant_avatar": assistant_avatar_key(),
        "profile": profile(),
        "unjudged_total": int(skipped.get("unjudged", 0)),
    }


if __name__ == "__main__":
    data = query_threads()
    for t in data["threads"]:
        print(f"{t['kind']:5} {t['title'][:26]:26} total={t['total']:3} unread={t['unread']} tasks={t['tasks']} | {t['last_sender']}: {t['preview'][:30]}")
