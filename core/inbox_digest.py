#!/usr/bin/env python3
"""Deterministic local digest generator (daily / weekly) for Tiny Inbox.

Aggregates SQLite messages and replies with zero LLM token cost, returning both
structured JSON (for the light popover UI) and clean Markdown ready for
copying or handing off to `day-close` / `weekly-archive`.
"""

from __future__ import annotations

import re
import time
from collections import Counter
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import inbox_profile
import inbox_store

TIMEZONE = ZoneInfo("Asia/Shanghai")
_IMG_RE = re.compile(r"(?:\[Image:\s*img_[A-Za-z0-9_-]+\]|!\[[^\]]*\]\(img_[A-Za-z0-9_-]+\))")
_MD_NOISE_RE = re.compile(r"(\*\*|__|`|~~|#{1,6}\s+)")


def _clean_snippet(text: str, limit: int = 84) -> str:
    s = _IMG_RE.sub("[图片]", str(text or ""))
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1", s)
    s = _MD_NOISE_RE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    return (s[:limit] + "…") if len(s) > limit else (s or "(空)")


def _period_bounds(period: str) -> tuple[float, str, str]:
    now = datetime.now(TIMEZONE)
    if period == "week":
        monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        label = f"本周（{monday.strftime('%m/%d')} - {now.strftime('%m/%d')}）"
        return monday.timestamp(), label, monday.strftime("%Y-%m-%d")
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    label = f"今日（{now.strftime('%Y-%m-%d')}）"
    return start.timestamp(), label, now.strftime("%Y-%m-%d")


def build_digest(period: str = "today") -> dict[str, Any]:
    period_key = "week" if period == "week" else "today"
    since_ts, period_label, start_date = _period_bounds(period_key)

    inbox_store.init_db()
    conn = inbox_store.connect_db()
    try:
        rows = conn.execute(
            """
            SELECT * FROM messages
            WHERE received_ts >= ?
            ORDER BY received_ts DESC
            """,
            (since_ts,),
        ).fetchall()
        msgs = [inbox_store._row_to_dict(r) for r in rows]

        rep_rows = conn.execute(
            """
            SELECT * FROM replies
            WHERE sent_ts >= ?
            ORDER BY sent_ts DESC
            """,
            (since_ts,),
        ).fetchall()
        replies = [dict(r) for r in rep_rows]

        fb_rows = conn.execute(
            "SELECT COUNT(*) AS cnt FROM feedback WHERE status = 'open'"
        ).fetchone()
        open_feedback_cnt = int(fb_rows["cnt"]) if fb_rows else 0
    finally:
        conn.close()

    total = len(msgs)
    unread_msgs = [m for m in msgs if not m.get("acked") and not m.get("archived")]
    bot_replied = [m for m in msgs if m.get("bot_reply_text") or m.get("triage") in {"auto_replied", "replied_and_task_logged"}]
    tasks = [m for m in msgs if m.get("task_summary") or m.get("todo_added")]
    mail_msgs = [m for m in msgs if m.get("source") != "lark"]
    lark_msgs = [m for m in msgs if m.get("source") == "lark"]
    manual_replies = [r for r in replies if r.get("identity") == "user"]

    channel_counts = Counter(str(m.get("channel") or m.get("source") or "未知") for m in msgs)
    sender_counts = Counter(str(m.get("sender_name") or "未知") for m in msgs)

    pending_highlights = [
        {
            "uid": m["uid"],
            "sender": m.get("sender_name") or "未知",
            "channel": m.get("channel") or m.get("source") or "",
            "time": str(m.get("sent_at") or "")[5:16],
            "summary": m.get("subject") or _clean_snippet(m.get("content") or "", 72),
        }
        for m in unread_msgs[:12]
    ]

    bot_highlights = [
        {
            "uid": m["uid"],
            "sender": m.get("sender_name") or "未知",
            "channel": m.get("channel") or "",
            "time": str(m.get("sent_at") or "")[5:16],
            "original": _clean_snippet(m.get("content") or "", 52),
            "reply": _clean_snippet(m.get("bot_reply_text") or m.get("watcher_note") or "", 90),
        }
        for m in bot_replied[:12]
    ]

    task_highlights = [
        {
            "uid": m["uid"],
            "sender": m.get("sender_name") or "未知",
            "channel": m.get("channel") or "",
            "time": str(m.get("sent_at") or "")[5:16],
            "task": m.get("task_summary") or m.get("subject") or _clean_snippet(m.get("content") or "", 80),
        }
        for m in tasks[:15]
    ]

    # Build clean Markdown digest
    md_lines = [
        f"## 消息沟通{'周报' if period_key == 'week' else '日报'} · {period_label}",
        "",
        f"- 收件总计：{total} 条（飞书 {len(lark_msgs)} 条，邮件 {len(mail_msgs)} 条）",
        f"- 仍未处理：{len(unread_msgs)} 条｜{inbox_profile.profile()["assistant_name"]}自动回复：{len(bot_replied)} 条｜提取待办：{len(tasks)} 条｜手动发出回复：{len(manual_replies)} 条",
    ]
    if pending_highlights:
        md_lines.extend(["", "### 尚未处理"])
        for it in pending_highlights:
            md_lines.append(f"- [{it['channel']}] **{it['sender']}**（{it['time']}）：{it['summary']}")
    if task_highlights:
        md_lines.extend(["", "### 沉淀待办"])
        for it in task_highlights:
            md_lines.append(f"- [ ] [{it['channel']} · {it['sender']}] {it['task']}")
    if bot_highlights:
        md_lines.extend(["", inbox_profile.named("### 助手已代回")])
        for it in bot_highlights:
            md_lines.append(f"- 回复 **{it['sender']}**（{it['channel']}）：{it['reply']}")
    if not pending_highlights and not task_highlights and not bot_highlights:
        md_lines.extend(["", "该时段暂无需要特别汇总的消息记录。"])

    return {
        "ok": True,
        "period": period_key,
        "label": period_label,
        "start_date": start_date,
        "generated_at": inbox_store.now_str(),
        "stats": {
            "total": total,
            "lark": len(lark_msgs),
            "mail": len(mail_msgs),
            "unread": len(unread_msgs),
            "bot_replied": len(bot_replied),
            "tasks": len(tasks),
            "manual_replies": len(manual_replies),
            "open_feedback": open_feedback_cnt,
        },
        "top_channels": [{"name": k, "count": v} for k, v in channel_counts.most_common(6)],
        "top_senders": [{"name": k, "count": v} for k, v in sender_counts.most_common(6)],
        "pending": pending_highlights,
        "tasks": task_highlights,
        "bot_replied": bot_highlights,
        "markdown": "\n".join(md_lines),
    }
