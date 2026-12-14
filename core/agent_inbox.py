#!/usr/bin/env python3
"""Local Agent Inbox daemon & CLI for Tiny Inbox.

Monitors whitelisted Feishu (Lark) chats/DMs via batched activity checks and paginated reconciliation
and agent.qq.com email via `agently-cli message +watch`, storing incoming
messages locally under ~/.agent-inbox/ so cross-platform agent hooks can
inject unread originals directly into active conversations.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import html
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from enum import Enum
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import inbox_api
import inbox_imap
import inbox_profile
import inbox_store
from lark_sync import LarkReader, QuotaExceeded

_IN_DAEMON_API = False


TIMEZONE = ZoneInfo("Asia/Shanghai")
INBOX_DIR = Path.home() / ".agent-inbox"
CONFIG_PATH = INBOX_DIR / "config.json"
INBOX_PATH = INBOX_DIR / "inbox.jsonl"
STATE_PATH = INBOX_DIR / "state.json"
LOCK_PATH = INBOX_DIR / ".lock"
LOG_PATH = INBOX_DIR / "daemon.log"
ERR_LOG_PATH = INBOX_DIR / "daemon.err.log"
LAUNCHD_LABEL = "com.tinyinbox.daemon"
LAUNCHD_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"

MAX_SEEN_IDS_PER_BUCKET = 500
MAX_INBOX_RECORDS = 300


DEFAULT_CONFIG: dict[str, Any] = {
    "lark": {
        "enabled": True,
        "bin": "lark-cli",
        "poll_interval_sec": 3600,
        "check_changes_sec": 180,
        "external_bot_replies": False,
        "event_ws_enabled": True,
        "watcher_enabled": True,
        # 主人自己的 open_id、助手机器人的 app_id 和 open_id，装的时候填
        "self_open_id": "",
        "self_bot_ids": [],
        "page_size": 50,
        # 要收哪些人的私聊、哪些群：[{"name": "张三", "open_id": "ou_xxx"}]、[{"name": "项目群", "chat_id": "oc_xxx"}]
        "users": [],
        "chats": [],
    },
    "agently_mail": {
        "enabled": False,
        "bin": "agently-cli",
        "watch_restart_sec": 10,
    },
    # 这份收件箱是谁的，字段说明见 inbox_profile.py
    "profile": {
        "owner_name": "",
        "assistant_name": "",
        "owner_mention_names": [],
        "workspace_root": "",
        "todo_staging_file": "inbox-todos.md",
    },
    "hook": {
        "max_items": 5,
        "max_body_chars": 1200,
        "max_age_hours": 24,
        "notify_desktop": False,
    },
}


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in {"script", "style", "head"}:
            self._skip_depth += 1
        elif lower in {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4"}:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in {"script", "style", "head"} and self._skip_depth > 0:
            self._skip_depth -= 1
        elif lower in {"p", "div", "li", "tr"}:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def text(self) -> str:
        raw = html.unescape("".join(self._parts))
        lines = [ln.strip() for ln in raw.splitlines()]
        compact: list[str] = []
        blank = False
        for ln in lines:
            if not ln:
                if not blank and compact:
                    compact.append("")
                blank = True
            else:
                compact.append(ln)
                blank = False
        return "\n".join(compact).strip()


def html_to_text(raw: str) -> str:
    parser = _HTMLTextExtractor()
    try:
        parser.feed(raw)
        parser.close()
        return parser.text()
    except Exception:
        return re.sub(r"<[^>]+>", " ", raw).strip()


def now_str() -> str:
    return datetime.now(TIMEZONE).strftime("%Y-%m-%d %H:%M:%S")


def log(msg: str) -> None:
    print(f"[{now_str()}] {msg}", flush=True)


def ensure_inbox_dir() -> None:
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(INBOX_DIR, 0o700)


@contextlib.contextmanager
def inbox_lock():
    ensure_inbox_dir()
    LOCK_PATH.touch(exist_ok=True)
    with LOCK_PATH.open("r+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    ensure_inbox_dir()
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(text, encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(tmp, mode)
    tmp.replace(path)


def load_config() -> dict[str, Any]:
    ensure_inbox_dir()
    if not CONFIG_PATH.is_file():
        return json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return json.loads(json.dumps(DEFAULT_CONFIG))


def init_config(force: bool = False) -> Path:
    ensure_inbox_dir()
    if CONFIG_PATH.is_file() and not force:
        return CONFIG_PATH
    atomic_write_text(
        CONFIG_PATH,
        json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2) + "\n",
    )
    return CONFIG_PATH


def _load_state_unlocked() -> dict[str, Any]:
    if not STATE_PATH.is_file():
        return {"lark_seen": {}, "mail_seen": [], "mail_seeded": False, "health": {}}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("lark_seen", {})
            data.setdefault("mail_seen", [])
            data.setdefault("mail_seeded", False)
            data.setdefault("health", {})
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"lark_seen": {}, "mail_seen": [], "mail_seeded": False, "health": {}}


def _save_state_unlocked(state: dict[str, Any]) -> None:
    atomic_write_text(STATE_PATH, json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def _load_inbox_unlocked() -> list[dict[str, Any]]:
    if not INBOX_PATH.is_file():
        return []
    items: list[dict[str, Any]] = []
    try:
        with INBOX_PATH.open("r", encoding="utf-8", errors="ignore") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and obj.get("uid"):
                    items.append(obj)
    except OSError:
        return []
    return items


def _save_inbox_unlocked(items: list[dict[str, Any]]) -> None:
    # Keep newest records bounded while preserving unacked recent items.
    if len(items) > MAX_INBOX_RECORDS:
        now_ts = time.time()
        keep: list[dict[str, Any]] = []
        older: list[dict[str, Any]] = []
        for item in items:
            age = now_ts - float(item.get("received_ts") or 0)
            if not item.get("acked") and age < 7 * 86400:
                keep.append(item)
            else:
                older.append(item)
        budget = max(0, MAX_INBOX_RECORDS - len(keep))
        items = older[-budget:] + keep if budget > 0 else keep
        items.sort(key=lambda x: float(x.get("received_ts") or 0))

    lines = [json.dumps(item, ensure_ascii=False) for item in items]
    atomic_write_text(INBOX_PATH, ("\n".join(lines) + "\n") if lines else "")


def append_messages(new_items: list[dict[str, Any]]) -> int:
    if not new_items:
        return 0
    # Dual-write: SQLite is the primary structured store; inbox.jsonl remains
    # updated for Claude Code hook compatibility.
    sql_added = 0
    try:
        sql_added = inbox_store.upsert_messages(new_items)
    except Exception as exc:
        log(f"[store] sqlite upsert warning: {exc}")

    with inbox_lock():
        effective_added = max(sql_added, _append_jsonl_unlocked(new_items))
    _notify_new_messages(effective_added)
    return effective_added


def _append_jsonl_unlocked(new_items: list[dict[str, Any]]) -> int:
    if not new_items:
        return 0
    existing = _load_inbox_unlocked()
    seen_uids = {str(it.get("uid")) for it in existing}
    added = 0
    for item in new_items:
        uid = str(item.get("uid") or "")
        if not uid or uid in seen_uids:
            continue
        existing.append(item)
        seen_uids.add(uid)
        added += 1
    if added > 0:
        _save_inbox_unlocked(existing)
    return added


def _notify_new_messages(effective_added: int) -> None:
    if effective_added > 0:
        if _IN_DAEMON_API:
            inbox_api.publish_update("new_messages")
        else:
            inbox_api.ping_running_api("new_messages")


def update_health(channel: str, ok: bool, detail: str = "") -> None:
    with inbox_lock():
        state = _load_state_unlocked()
        health = state.setdefault("health", {})
        health[channel] = {
            "ok": ok,
            "updated_at": now_str(),
            "updated_ts": int(time.time()),
            "detail": detail[:240],
        }
        health["daemon_pid"] = os.getpid()
        _save_state_unlocked(state)


def parse_first_json_object(raw: str) -> dict[str, Any] | None:
    start = raw.find("{")
    if start == -1:
        return None
    decoder = json.JSONDecoder()
    try:
        obj, _ = decoder.raw_decode(raw[start:])
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def build_exec_env() -> dict[str, str]:
    env = os.environ.copy()
    extra_paths = [
        str(Path.home() / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    current = env.get("PATH", "")
    parts = [p for p in current.split(":") if p]
    for p in reversed(extra_paths):
        if p not in parts:
            parts.insert(0, p)
    env["PATH"] = ":".join(parts)
    return env


def _trim_seen(ids: list[str]) -> list[str]:
    if len(ids) <= MAX_SEEN_IDS_PER_BUCKET:
        return ids
    return ids[-MAX_SEEN_IDS_PER_BUCKET:]


def reconciliation_seconds(config: dict) -> int:
    # 兼容原来按秒扫全量的配置，升级时不重写用户文件。
    seconds = int(config.get("poll_interval_sec") or 3600)
    return seconds if seconds >= 600 else 3600


def change_check_seconds(config: dict) -> int:
    return max(60, int(config.get("check_changes_sec") or 180))


def message_time(msg: dict) -> int:
    # 补拉旧消息时，值守的过期判断必须使用发送时间。
    raw = str(msg.get("create_time") or "")
    if raw.isdigit():
        value = int(raw)
        return value // 1000 if value > 100_000_000_000 else value
    try:
        dt = datetime.fromisoformat(raw)
        return int((dt if dt.tzinfo else dt.replace(tzinfo=TIMEZONE)).timestamp())
    except (ValueError, OverflowError):
        return 0


class SyncMode(Enum):
    MANUAL = "manual"
    SCHEDULED = "scheduled"
    SEED = "seed"


def poll_lark_once(cfg: dict[str, Any], mode: SyncMode = SyncMode.MANUAL) -> tuple[int, list[str]]:
    lark_cfg = cfg.get("lark") or {}
    if not lark_cfg.get("enabled", True):
        return 0, []

    # 手动、定时和 CLI 同步不能同时读写飞书进度。网络请求不占用收件箱的读写锁。
    ensure_inbox_dir()
    with (INBOX_DIR / ".lark-poll.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0, ["已有飞书同步在运行"]
        return _sync_lark(lark_cfg, mode)


def _sync_lark(lark_cfg: dict, mode: SyncMode) -> tuple[int, list[str]]:
    self_open_id = str(lark_cfg.get("self_open_id") or "")
    self_bot_ids = set(lark_cfg.get("self_bot_ids") or [])
    reader = LarkReader(lark_cfg, build_exec_env())
    end = int(time.time())
    month = datetime.fromtimestamp(end, TIMEZONE).strftime("%Y-%m")
    users = {u["open_id"]: u.get("name") or u["open_id"] for u in lark_cfg.get("users", [])
             if isinstance(u, dict) and u.get("open_id")}
    groups = {c["chat_id"]: c.get("name") or c["chat_id"] for c in lark_cfg.get("chats", [])
              if isinstance(c, dict) and c.get("chat_id")}
    if not users and not groups:
        return 0, []
    with inbox_lock():
        state = _load_state_unlocked()
        sync = state.setdefault("lark_sync", {})
        if sync.get("blocked_month") == month:
            return 0, ["飞书本月额度耗尽，保留进度等待下月"]
        if sync.pop("blocked_month", None):
            sync.pop("last_full", None)
        cursors = sync.setdefault("through", {})
        # 老版本已有去重记录的会话从上次轮询附近接续。新会话先建立基线。
        previous = (state["health"].get("lark") or {}).get("updated_ts") or end
        buckets = {f"user:{oid}" for oid in users} | {f"chat:{cid}" for cid in groups}
        # 移出白名单后停止追踪。以后重新接入时不补拉停用期间的私聊。
        for removed in cursors.keys() - buckets:
            del cursors[removed]
            state["lark_seen"].pop(removed, None)
        new = buckets - cursors.keys()
        baseline = new - state["lark_seen"].keys()
        for key in new:
            cursors[key] = end if key in baseline else min(previous, end)
        _save_state_unlocked(state)

    errors = []
    fetched = []
    full = (
        mode is not SyncMode.SCHEDULED or bool(new)
        or end - sync.get("last_full", 0) >= reconciliation_seconds(lark_cfg)
    )
    mapping = sync.get("private_chats", {}) if self_open_id == sync.get("owner") else {}
    blocked = False
    active = set()
    try:
        if full and users:
            try:
                mapping = reader.resolve_users(list(users), self_open_id)
            except RuntimeError as exc:
                errors.append(f"私聊 ID 查询失败，按人补查 {exc}")
                mapping = {}

        targets = {f"chat:{cid}": (f"群聊:{name}", ["--chat-id", cid]) for cid, name in groups.items()}
        for oid, name in users.items():
            flag = ["--chat-id", mapping[oid]] if oid in mapping else ["--user-id", oid]
            targets[f"user:{oid}"] = (f"私聊:{name}", flag)

        if full:
            active = set(targets)
        else:
            chats = {args[1]: key for key, (_, args) in targets.items() if args[0] == "--chat-id"}
            active = set(sync.get("retry", []))
            try:
                active.update(reader.changed(chats, state["lark_seen"], end - 600, end))
            except RuntimeError as exc:
                errors.append(f"变化检测失败，保留定时补查 {exc}")

        for bucket, (channel_label, args) in targets.items():
            if bucket not in active:
                continue
            try:
                messages = reader.history(args, cursors[bucket] - 120, end)
            except RuntimeError as exc:
                errors.append(f"{channel_label}: {exc}")
                continue
            fetched.append((bucket, channel_label, messages))
    except QuotaExceeded:
        blocked = True
        errors.append("飞书当月额度耗尽 99991403")

    to_append: list[dict[str, Any]] = []
    with inbox_lock():
        state = _load_state_unlocked()
        lark_seen: dict[str, list[str]] = state.setdefault("lark_seen", {})

        for bucket, channel_label, messages in fetched:
            seen_list: list[str] = list(lark_seen.get(bucket) or [])
            seen_set = set(seen_list)

            prev_sender_id = ""
            for msg in messages:
                if not isinstance(msg, dict):
                    continue
                # 这条是不是紧跟在助手的话后面（主人接着助手的话往下说，不点名也是在对它说）
                _cur_sender = msg.get("sender") if isinstance(msg.get("sender"), dict) else {}
                follows_assistant = prev_sender_id in self_bot_ids
                prev_sender_id = str(_cur_sender.get("id") or "")
                mid = str(msg.get("message_id") or "")
                if not mid or mid in seen_set:
                    continue
                seen_set.add(mid)
                seen_list.append(mid)

                if mode is SyncMode.SEED or bucket in baseline:
                    continue
                if msg.get("deleted"):
                    continue

                sender = msg.get("sender") if isinstance(msg.get("sender"), dict) else {}
                sender_id = str(sender.get("id") or "")
                sender_type = str(sender.get("sender_type") or "")
                sender_name = str(sender.get("name") or sender_id or "未知发件人")
                msg_type = str(msg.get("msg_type") or "text")
                if msg_type == "system":
                    continue
                is_owner_msg = bool(self_open_id and sender_id == self_open_id)
                if is_owner_msg:
                    # 主人自己的发言一般不入库；在群里点名叫助手的那几句要留下，交给值守当指令
                    owner_followup = channel_label.startswith("群聊:") and follows_assistant
                    if not (owner_followup or owner_calls_assistant(channel_label, str(msg.get("content") or ""))):
                        continue
                    sender_name = inbox_profile.profile()["owner_name"]
                else:
                    owner_followup = False
                if sender_id in self_bot_ids or sender_name == inbox_profile.profile()["assistant_name"]:
                    continue

                content = str(msg.get("content") or "").strip()
                if not content:
                    content = f"[{msg_type} 消息]"

                sent_ts = message_time(msg)
                handled_elsewhere = lark_cfg.get("external_bot_replies", False) and any(
                    isinstance(m, dict) and m.get("id") in self_bot_ids for m in msg.get("mentions") or []
                )
                to_append.append(
                    {
                        "uid": f"lark:{mid}",
                        "source": "lark",
                        "channel": channel_label,
                        "chat_id": str(msg.get("chat_id") or ""),
                        "sender_name": sender_name,
                        "sender_id": sender_id,
                        "sender_type": sender_type,
                        "subject": "",
                        "content": content,
                        "msg_type": msg_type,
                        "attachments": [],
                        "link": str(msg.get("message_app_link") or ""),
                        "sent_at": str(msg.get("create_time") or now_str()),
                        "received_ts": sent_ts or end,
                        "watcher_done": handled_elsewhere or not sent_ts,
                        # 主人自己的话不算他的未读，但还要过一次值守（owner_pending）
                        "acked": is_owner_msg,
                        "owner_pending": is_owner_msg,
                        "delivered_sessions": [],
                        "owner_followup": owner_followup,
                    }
                )

            lark_seen[bucket] = _trim_seen(seen_list)

        # 进度只跟随已完整翻页且成功落库的会话。中途退出时用 UID 安全重放。
        sql_added = inbox_store.upsert_messages(to_append)
        added = max(sql_added, _append_jsonl_unlocked(to_append))
        completed = {bucket for bucket, _, _ in fetched}
        for bucket in completed:
            cursors[bucket] = end
        if blocked:
            sync["blocked_month"] = month
        else:
            if full:
                sync["last_full"] = end
                sync["private_chats"] = mapping
                sync["owner"] = self_open_id
            sync["retry"] = sorted((active & targets.keys()) - completed)
        sync["last_calls"] = reader.calls
        sync["last_checked"] = len(completed)
        state["lark_sync"] = sync
        _save_state_unlocked(state)

    _notify_new_messages(added)
    summary = f"{'full' if full else 'changes'} checked {len(completed)}/{len(users) + len(groups)}, cli={reader.calls}, +{added}"
    update_health("lark", not errors, "; ".join([summary, *errors[:3]]))
    return added, errors


def _format_mail_record(msg: dict[str, Any]) -> dict[str, Any] | None:
    mid = str(msg.get("message_id") or "")
    if not mid:
        return None

    dir_field = msg.get("dir")
    dir_name = ""
    if isinstance(dir_field, dict):
        dir_name = str(dir_field.get("dir_name") or "").lower()
    elif isinstance(dir_field, str):
        dir_name = dir_field.lower()
    if dir_name in {"sent", "trash", "spam"}:
        return None

    sender_obj = msg.get("from") if isinstance(msg.get("from"), dict) else {}
    sender_name = str(sender_obj.get("name") or sender_obj.get("email") or "未知发件人")
    sender_email = str(sender_obj.get("email") or "")
    subject = str(msg.get("subject") or "(无主题)").strip()

    body = str(msg.get("body") or "").strip()
    body_fmt = str(msg.get("body_format") or "").upper()
    if body and body_fmt == "HTML":
        body = html_to_text(body)
    if not body:
        body = str(msg.get("snippet") or "").strip()
    if not body:
        body = "(无正文内容)"

    atts_raw = msg.get("attachments") if isinstance(msg.get("attachments"), list) else []
    attachments: list[str] = []
    for att in atts_raw:
        if isinstance(att, dict):
            fname = att.get("filename") or att.get("name") or att.get("attachment_id")
            if fname:
                attachments.append(str(fname))

    return {
        "uid": f"mail:{mid}",
        "source": "agently_mail",
        "channel": "agent.qq.com",
        "chat_id": "",
        "sender_name": sender_name if not sender_email or sender_name == sender_email else f"{sender_name} <{sender_email}>",
        "sender_id": sender_email or sender_name,
        "subject": subject,
        "content": body,
        "msg_type": "email",
        "attachments": attachments,
        "link": "",
        "sent_at": str(msg.get("created_at") or now_str()),
        "received_ts": int(time.time()),
        "acked": False,
        "delivered_sessions": [],
    }


def poll_mail_list_once(cfg: dict[str, Any], seed_only: bool = False) -> tuple[int, str]:
    mail_cfg = cfg.get("agently_mail") or {}
    if not mail_cfg.get("enabled", True):
        return 0, ""

    mail_bin = str(mail_cfg.get("bin") or "agently-cli")
    env = build_exec_env()
    cmd = [mail_bin, "message", "+list", "--dir", "inbox", "--limit", "10"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20, env=env, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        update_health("agently_mail", False, str(exc))
        return 0, str(exc)

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()[:200]
        update_health("agently_mail", False, err)
        return 0, err

    payload = parse_first_json_object(proc.stdout)
    if not payload or not payload.get("ok"):
        err = "invalid response from agently-cli +list"
        update_health("agently_mail", False, err)
        return 0, err

    rows = ((payload.get("data") or {}).get("data")) or []
    if not isinstance(rows, list):
        return 0, ""

    to_fetch_ids: list[str] = []
    with inbox_lock():
        state = _load_state_unlocked()
        already_seeded = bool(state.get("mail_seeded"))
        seen_list: list[str] = list(state.get("mail_seen") or [])
        seen_set = set(seen_list)

        for row in reversed(rows):
            if not isinstance(row, dict):
                continue
            mid = str(row.get("message_id") or "")
            if not mid or mid in seen_set:
                continue
            seen_set.add(mid)
            seen_list.append(mid)
            if not seed_only and already_seeded:
                to_fetch_ids.append(mid)

        state["mail_seen"] = _trim_seen(seen_list)
        state["mail_seeded"] = True
        _save_state_unlocked(state)

    to_append: list[dict[str, Any]] = []
    for mid in to_fetch_ids:
        try:
            rproc = subprocess.run(
                [mail_bin, "message", "+read", "--id", mid],
                capture_output=True,
                text=True,
                timeout=20,
                env=env,
                check=False,
            )
            rpayload = parse_first_json_object(rproc.stdout) if rproc.returncode == 0 else None
            msg_obj = (rpayload or {}).get("data") if isinstance(rpayload, dict) else None
            if isinstance(msg_obj, dict):
                rec = _format_mail_record(msg_obj)
                if rec:
                    to_append.append(rec)
        except (OSError, subprocess.TimeoutExpired):
            continue

    added = append_messages(to_append)
    update_health("agently_mail", True, f"list sync ok, +{added}")
    return added, ""


def ingest_mail_watch_event(obj: dict[str, Any]) -> int:
    msg_obj = obj.get("message") if isinstance(obj.get("message"), dict) else None
    if not msg_obj:
        return 0
    mid = str(msg_obj.get("message_id") or "")
    if not mid:
        return 0

    with inbox_lock():
        state = _load_state_unlocked()
        seen_list: list[str] = list(state.get("mail_seen") or [])
        if mid in seen_list:
            return 0
        seen_list.append(mid)
        state["mail_seen"] = _trim_seen(seen_list)
        state["mail_seeded"] = True
        _save_state_unlocked(state)

    rec = _format_mail_record(msg_obj)
    if not rec:
        return 0
    added = append_messages([rec])
    update_health("agently_mail", True, f"watch received {mid}")
    return added


def mail_watch_loop(stop_event: threading.Event, cfg_loader) -> None:
    env = build_exec_env()
    while not stop_event.is_set():
        cfg = cfg_loader()
        mail_cfg = cfg.get("agently_mail") or {}
        if not mail_cfg.get("enabled", True):
            stop_event.wait(10)
            continue

        # Ensure baseline seeded or catch up emails missed during disconnect
        added, err = poll_mail_list_once(cfg, seed_only=False)
        if added:
            log(f"[mail] catch-up added {added} message(s)")
        if err:
            log(f"[mail] list sync warning: {err}")

        mail_bin = str(mail_cfg.get("bin") or "agently-cli")
        restart_sec = max(3, int(mail_cfg.get("watch_restart_sec") or 10))
        cmd = [mail_bin, "message", "+watch", "--msg-format", "full"]
        proc: subprocess.Popen[str] | None = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=env,
            )
            update_health("agently_mail", True, f"watch active (pid={proc.pid})")
            log(f"[mail] started agently-cli +watch (pid={proc.pid})")

            def _watch_killer() -> None:
                stop_event.wait()
                if proc and proc.poll() is None:
                    with contextlib.suppress(OSError):
                        proc.terminate()

            killer = threading.Thread(target=_watch_killer, daemon=True)
            killer.start()

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                if stop_event.is_set():
                    break
                line = raw_line.strip()
                if not line:
                    continue
                obj = parse_first_json_object(line)
                if not obj:
                    continue
                if obj.get("fetch_error"):
                    log(f"[mail] watch fetch_error: {obj.get('fetch_error')}")
                    continue
                got = ingest_mail_watch_event(obj)
                if got:
                    log(f"[mail] new email ingested (+{got})")

            ret = proc.wait(timeout=5)
            stderr_tail = ""
            if proc.stderr:
                stderr_tail = proc.stderr.read().strip()[-200:]
            if not stop_event.is_set():
                detail = f"+watch exited code={ret}" + (f": {stderr_tail}" if stderr_tail else "")
                log(f"[mail] {detail}, retrying in {restart_sec}s")
                update_health("agently_mail", False, detail)
        except Exception as exc:
            log(f"[mail] watch error: {exc}, retrying in {restart_sec}s")
            update_health("agently_mail", False, str(exc))
        finally:
            if proc and proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.terminate()
                    proc.wait(timeout=3)

        if not stop_event.is_set():
            stop_event.wait(restart_sec)


def trigger_watcher_async(cfg: dict[str, Any]) -> None:
    lark_cfg = cfg.get("lark") or {}
    if not lark_cfg.get("watcher_enabled", True):
        return
    watcher_script = Path(__file__).resolve().parent / "feishu_watcher.py"
    if not watcher_script.is_file():
        return
    env = build_exec_env()
    try:
        subprocess.Popen(
            [sys.executable, str(watcher_script), "run"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        log(f"[watcher] spawn failed: {exc}")


def owner_calls_assistant(channel_label: str, content: str) -> bool:
    """主人在群里的这句话有没有点到助手的名字（@ 或直接叫名字都算）。"""
    name = inbox_profile.profile()["assistant_name"]
    return channel_label.startswith("群聊:") and bool(name) and name.lower() in content.lower()


def ingest_lark_ws_event(obj: dict[str, Any], cfg: dict[str, Any]) -> int:
    mid = str(obj.get("message_id") or obj.get("id") or "")
    if not mid:
        return 0
    lark_cfg = cfg.get("lark") or {}
    self_open_id = str(lark_cfg.get("self_open_id") or "")
    self_bot_ids = {str(x) for x in (lark_cfg.get("self_bot_ids") or [])}

    msg_type = str(obj.get("message_type") or "text")
    if msg_type == "system":
        return 0
    sender_id = str(obj.get("sender_id") or "")
    sender_type = str(obj.get("sender_type") or "")
    if not sender_id or sender_id in self_bot_ids:
        return 0

    chat_type = str(obj.get("chat_type") or "")
    chat_id = str(obj.get("chat_id") or "")

    # 仅接收私聊助手的消息，或白名单群里的消息（跳过未列入白名单的外部群）
    chat_map = {str(c.get("chat_id")): str(c.get("name") or c.get("chat_id")) for c in (lark_cfg.get("chats") or []) if isinstance(c, dict) and c.get("chat_id")}
    user_map = {str(u.get("open_id")): str(u.get("name") or u.get("open_id")) for u in (lark_cfg.get("users") or []) if isinstance(u, dict) and u.get("open_id")}

    # 主人自己发给助手的私聊不触发自动回复循环；群里的发言只留点名叫助手的那几句
    is_owner = bool(self_open_id and sender_id == self_open_id)
    if is_owner and not (chat_type == "group" and owner_calls_assistant("群聊:", str(obj.get("content") or ""))):
        return 0

    sender_name = inbox_profile.profile()["owner_name"] if is_owner else (user_map.get(sender_id) or sender_id)
    if chat_type == "p2p":
        channel_label = f"私聊助手:{sender_name}"
        bucket = f"bot_p2p:{chat_id or sender_id}"
    elif chat_type == "group":
        if chat_id not in chat_map:
            return 0
        channel_label = f"群聊:{chat_map[chat_id]}"
        bucket = f"chat:{chat_id}"
    else:
        return 0

    content = str(obj.get("content") or "").strip() or f"[{msg_type} 消息]"
    sent_at = now_str()
    ts_ms = obj.get("create_time") or obj.get("timestamp")
    if ts_ms:
        with contextlib.suppress(ValueError, TypeError):
            sent_at = datetime.fromtimestamp(int(str(ts_ms)) / 1000.0, tz=TIMEZONE).strftime("%Y-%m-%d %H:%M")

    rec = {
        "uid": f"lark:{mid}",
        "source": "lark",
        "channel": channel_label,
        "chat_id": chat_id,
        "sender_name": sender_name,
        "sender_id": sender_id,
        "sender_type": sender_type,
        "subject": "",
        "content": content,
        "msg_type": msg_type,
        "attachments": [],
        "link": "",
        "sent_at": sent_at,
        "received_ts": int(time.time()),
        "acked": is_owner,
        "owner_pending": is_owner,
        "delivered_sessions": [],
        "via": "ws_event",
    }
    # 长连接与历史补拉共享写入锁，防止两路同时认领同一条消息。
    with inbox_lock():
        state = _load_state_unlocked()
        seen = state["lark_seen"].setdefault(bucket, [])
        if mid in seen:
            return 0
        added = max(inbox_store.upsert_messages([rec]), _append_jsonl_unlocked([rec]))
        state["lark_seen"][bucket] = _trim_seen([*seen, mid])
        _save_state_unlocked(state)
    _notify_new_messages(added)
    update_health("lark_ws", True, f"event received {mid} ({channel_label})")
    return added


def lark_event_watch_loop(stop_event: threading.Event, cfg_loader) -> None:
    env = build_exec_env()
    env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
    env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"
    while not stop_event.is_set():
        cfg = cfg_loader()
        lark_cfg = cfg.get("lark") or {}
        if not lark_cfg.get("enabled", True) or not lark_cfg.get("event_ws_enabled", True):
            stop_event.wait(10)
            continue

        lark_bin = str(lark_cfg.get("bin") or "lark-cli")
        cmd = [lark_bin, "event", "consume", "im.message.receive_v1", "--as", "bot"]
        proc: subprocess.Popen[str] | None = None
        try:
            # stdin=PIPE 保持永不 EOF，避免 event consume 提前退出
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=env,
            )
            update_health("lark_ws", True, f"ws connecting (pid={proc.pid})")
            log(f"[lark-ws] started event consume im.message.receive_v1 (pid={proc.pid})")

            def _ws_killer() -> None:
                stop_event.wait()
                if proc and proc.poll() is None:
                    with contextlib.suppress(OSError):
                        proc.terminate()

            killer = threading.Thread(target=_ws_killer, daemon=True)
            killer.start()

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                if stop_event.is_set():
                    break
                line = raw_line.strip()
                if not line:
                    continue
                obj = parse_first_json_object(line)
                if not obj:
                    continue
                got = ingest_lark_ws_event(obj, cfg_loader())
                if got:
                    log(f"[lark-ws] realtime message ingested (+{got}), triggering watcher")
                    trigger_watcher_async(cfg_loader())

            ret = proc.wait(timeout=5)
            stderr_tail = ""
            if proc.stderr:
                stderr_tail = proc.stderr.read().strip()[-240:]
            if not stop_event.is_set():
                detail = f"event consume exited code={ret}" + (f": {stderr_tail}" if stderr_tail else "")
                log(f"[lark-ws] {detail}, retrying in 10s")
                update_health("lark_ws", False, detail)
        except Exception as exc:
            log(f"[lark-ws] error: {exc}, retrying in 10s")
            update_health("lark_ws", False, str(exc))
        finally:
            if proc and proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.terminate()
                    proc.wait(timeout=3)

        if not stop_event.is_set():
            stop_event.wait(10)


def imap_poll_loop(stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        try:
            accounts = inbox_imap.load_accounts(ensure_default=True)
            enabled = [a for a in accounts if a.get("enabled")]
            if enabled:
                recs, errors = inbox_imap.poll_all_imap_accounts()
                added = append_messages(recs) if recs else 0
                if added:
                    log(f"[imap] new emails ingested (+{added})")
                if errors:
                    update_health("imap_mail", False, "; ".join(errors[:2]))
                else:
                    update_health("imap_mail", True, f"{len(enabled)} account(s) synced, +{added}")
            else:
                update_health("imap_mail", True, "no enabled IMAP account configured")
        except Exception as exc:
            log(f"[imap] poll exception: {exc}")
            update_health("imap_mail", False, str(exc))
        stop_event.wait(60)


def run_daemon() -> int:
    global _IN_DAEMON_API
    init_config(force=False)
    inbox_store.init_db()
    stop_event = threading.Event()

    def _handle_sig(signum: int, _frame: Any) -> None:
        log(f"[daemon] received signal {signum}, shutting down...")
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    def _manual_sync() -> dict[str, Any]:
        cfg = load_config()
        la, lerrs = poll_lark_once(cfg)
        ma, merr = poll_mail_list_once(cfg, seed_only=False)
        imap_recs, ierrs = inbox_imap.poll_all_imap_accounts()
        ia = append_messages(imap_recs) if imap_recs else 0
        if la:
            trigger_watcher_async(cfg)
        all_errs = [*lerrs, *([merr] if merr else []), *ierrs]
        return {"ok": True, "lark_added": la, "agently_mail_added": ma, "imap_added": ia, "errors": all_errs}

    api_port = int(os.environ.get("INBOX_API_PORT", inbox_api.DEFAULT_PORT))
    api_server, _, actual_port, _ = inbox_api.start_api_server(port=api_port, sync_callback=_manual_sync)
    _IN_DAEMON_API = True

    log(f"[daemon] starting agent-inbox (pid={os.getpid()}, api=http://127.0.0.1:{actual_port})")
    mail_thread = threading.Thread(target=mail_watch_loop, args=(stop_event, load_config), daemon=True)
    mail_thread.start()
    lark_ws_thread = threading.Thread(target=lark_event_watch_loop, args=(stop_event, load_config), daemon=True)
    lark_ws_thread.start()
    imap_thread = threading.Thread(target=imap_poll_loop, args=(stop_event,), daemon=True)
    imap_thread.start()

    while not stop_event.is_set():
        cfg = load_config()
        interval = change_check_seconds(cfg.get("lark") or {})
        with inbox_lock():
            blocked = _load_state_unlocked().get("lark_sync", {}).get("blocked_month") == now_str()[:7]
        if blocked:
            stop_event.wait(interval)
            continue
        try:
            added, errors = poll_lark_once(cfg, SyncMode.SCHEDULED)
            if added:
                log(f"[lark] new messages ingested (+{added}), triggering watcher")
                trigger_watcher_async(cfg)
            if errors:
                log(f"[lark] partial errors: {'; '.join(errors[:2])}")
        except Exception as exc:
            log(f"[lark] poll exception: {exc}")
            update_health("lark", False, str(exc))
        stop_event.wait(interval)

    with contextlib.suppress(Exception):
        api_server.shutdown()
    mail_thread.join(timeout=5)
    lark_ws_thread.join(timeout=5)
    imap_thread.join(timeout=5)
    log("[daemon] stopped cleanly")
    return 0


def _check_lark_reply_scope() -> str | None:
    try:
        proc = subprocess.run(
            ["lark-cli", "auth", "status", "--json"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    raw = (proc.stdout or "").strip()
    start = raw.find("{")
    if proc.returncode != 0 or start < 0:
        return None
    try:
        data = json.loads(raw[start:])
    except json.JSONDecodeError:
        return None
    user_info = (data.get("identities") or {}).get("user") or {}
    if not user_info.get("available"):
        return '未登录用户身份（界面直接回复飞书消息会失败，请运行：lark-cli auth login --scope "im:message.send_as_user"）'
    scopes = set(str(user_info.get("scope") or "").split())
    if "im:message.send_as_user" not in scopes:
        return '缺少 im:message.send_as_user（界面直接回复飞书消息会失败，请运行：lark-cli auth login --scope "im:message.send_as_user"）'
    return "正常（已授权 im:message.send_as_user）"


def cmd_status() -> int:
    cfg = load_config()
    with inbox_lock():
        state = _load_state_unlocked()
        items = _load_inbox_unlocked()

    unread = [it for it in items if not it.get("acked")]
    health = state.get("health") or {}
    pid = health.get("daemon_pid")
    alive = False
    if isinstance(pid, int) and pid > 0:
        try:
            os.kill(pid, 0)
            alive = True
        except OSError:
            alive = False

    lark_cfg = cfg.get("lark") or {}
    print(f"配置文件：{CONFIG_PATH} ({'已存在' if CONFIG_PATH.is_file() else '未初始化'})")
    print(f"收件箱文件：{INBOX_PATH}（总计 {len(items)} 条，未读 {len(unread)} 条）")
    print(f"守护进程：{'运行中 (pid=' + str(pid) + ')' if alive else '未运行'}")
    print(
        f"飞书白名单：{len(lark_cfg.get('users') or [])} 个私聊 + {len(lark_cfg.get('chats') or [])} 个群"
        f"（变化检测 {change_check_seconds(lark_cfg)}s，逐会话核对 {reconciliation_seconds(lark_cfg)}s）"
    )
    if lark_cfg.get("enabled", True):
        scope_status = _check_lark_reply_scope()
        if scope_status:
            print(f"飞书回复权限：{scope_status}")
    for key in ("lark", "lark_ws", "agently_mail", "imap_mail"):
        info = health.get(key)
        if isinstance(info, dict):
            flag = "正常" if info.get("ok") else "异常"
            print(f"通道 {key}：{flag} | {info.get('updated_at')} | {info.get('detail')}")
        else:
            print(f"通道 {key}：尚无运行记录")
    counts = inbox_store.get_counts()
    api_info = inbox_api._load_json_file(inbox_api.API_INFO_PATH, {})
    print(f"SQLite 收件箱：{inbox_store.DB_PATH}（活跃 {counts.get('total_active', 0)} 条，未读 {counts.get('unread', 0)} 条）")
    if isinstance(api_info, dict) and api_info.get("port"):
        print(f"本地 API：http://127.0.0.1:{api_info['port']} (pid={api_info.get('pid')})")
    print(f"LaunchAgent：{'已安装' if LAUNCHD_PLIST.is_file() else '未安装'} ({LAUNCHD_PLIST})")
    return 0


def cmd_list(show_all: bool, limit: int) -> int:
    with inbox_lock():
        items = _load_inbox_unlocked()
    filtered = items if show_all else [it for it in items if not it.get("acked")]
    filtered = filtered[-limit:]
    if not filtered:
        print("暂无未读消息。" if not show_all else "收件箱为空。")
        return 0
    for idx, it in enumerate(filtered, 1):
        status = "已读" if it.get("acked") else "未读"
        subj = f" | 主题：{it['subject']}" if it.get("subject") else ""
        preview = str(it.get("content") or "").replace("\n", " ")[:120]
        print(f"{idx}. [{status}][{it.get('channel')}] {it.get('sender_name')}{subj} ({it.get('sent_at')})")
        print(f"   uid: {it.get('uid')}")
        print(f"   内容: {preview}")
    return 0


def cmd_show(uid: str) -> int:
    with inbox_lock():
        items = _load_inbox_unlocked()
    for it in items:
        if it.get("uid") == uid:
            print(json.dumps(it, ensure_ascii=False, indent=2))
            return 0
    print(f"未找到 uid: {uid}", file=sys.stderr)
    return 1


def cmd_ack(uids: list[str], ack_all: bool) -> int:
    sql_changed = inbox_store.set_acked(uids=uids, ack_all=ack_all, acked=True)
    with inbox_lock():
        items = _load_inbox_unlocked()
        changed = 0
        uid_set = set(uids)
        for it in items:
            if it.get("acked"):
                continue
            if ack_all or it.get("uid") in uid_set:
                it["acked"] = True
                changed += 1
        if changed:
            _save_inbox_unlocked(items)
    if max(changed, sql_changed) > 0:
        inbox_api.ping_running_api("cli_ack")
    print(f"已标记 {max(changed, sql_changed)} 条消息为已读。")
    return 0


def cmd_unjudged(period: str, limit: int) -> int:
    """列出值守没有逐条判定的群消息（群里没提到主人的那些），按会话分组，给做日结的助手读。"""
    import inbox_digest
    import inbox_threads

    since_ts = inbox_digest._period_bounds("week" if period == "week" else "today")[0]
    conn = inbox_store.connect_db()
    try:
        rows = conn.execute(
            "SELECT uid, channel, sender_name, sent_at, content FROM messages "
            "WHERE received_ts >= ? AND triage = 'unjudged' AND archived = 0 ORDER BY channel, received_ts ASC",
            (since_ts,),
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        print("这段时间没有未判定的群消息。")
        return 0
    print(f"未判定的群消息共 {len(rows)} 条（群里没有提到主人，值守没有逐条看）。每行：uid｜时间｜谁｜内容")
    last = None
    shown = 0
    for r in rows:
        if r["channel"] != last:
            last = r["channel"]
            print(f"\n## {last}")
        if shown >= limit:
            continue
        shown += 1
        text = inbox_threads._snip(r["content"] or "", 160)
        print(f"{r['uid']}｜{str(r['sent_at'])[11:16]}｜{r['sender_name']}｜{text}")
    if len(rows) > shown:
        print(f"\n（只显示了前 {shown} 条，用 --limit 调大）")
    print("\n看完后，值得主人留意的用 `agent_inbox.py flag <uid> --note 一句理由` 标成「可能与你有关」。")
    return 0


def cmd_flag(uids: list[str], note: str) -> int:
    changed = inbox_store.set_triage(uids, "maybe_related", maybe_note=note[:200])
    if changed:
        inbox_api.ping_running_api("cli_flag")
    print(f"已把 {changed} 条标成「可能与你有关」。")
    return 0


def cmd_log_action(kind: str, title: str, detail: str, source: str, link: str) -> int:
    action_id = inbox_store.add_action(kind=kind, title=title, detail=detail, source=source, link=link)
    inbox_api.ping_running_api("cli_action")
    print(f"已登记到经手记录（id {action_id}）。")
    return 0


def cmd_ingest(source: str, label: str, file: str) -> int:
    """从 JSON 文件或标准输入读一个条目数组，投进一个只读的条目流来源。"""
    import inbox_sources

    raw = sys.stdin.read() if file == "-" else Path(file).read_text(encoding="utf-8")
    items = json.loads(raw)
    if isinstance(items, dict):
        items = items.get("items") or []
    try:
        res = inbox_sources.ingest(source, items, label=label)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if res["added"]:
        inbox_api.ping_running_api("cli_ingest")
    print(f"来源 {source}：收到 {res['received']} 条，新入库 {res['added']} 条。")
    return 0


def cmd_inject_test(source: str, channel: str, sender: str, subject: str, text: str) -> int:
    uid = f"test:{int(time.time() * 1000)}"
    rec = {
        "uid": uid,
        "source": source,
        "channel": channel,
        "chat_id": "",
        "sender_name": sender,
        "sender_id": "test_sender",
        "subject": subject,
        "content": text,
        "msg_type": "email" if source == "agently_mail" else "text",
        "attachments": [],
        "link": "",
        "sent_at": now_str(),
        "received_ts": int(time.time()),
        "acked": False,
        "delivered_sessions": [],
    }
    append_messages([rec])
    print(f"已写入测试消息：{uid}")
    return 0


def cmd_install_launchd() -> int:
    init_config(force=False)
    script_path = str(Path(__file__).resolve())
    python_path = sys.executable
    path_env = build_exec_env()["PATH"]
    plist_content = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{LAUNCHD_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>{python_path}</string>
        <string>{script_path}</string>
        <string>daemon</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>{path_env}</string>
        <key>HOME</key>
        <string>{Path.home()}</string>
        <key>PYTHONUNBUFFERED</key>
        <string>1</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>10</integer>
    <key>StandardOutPath</key>
    <string>{LOG_PATH}</string>
    <key>StandardErrorPath</key>
    <string>{ERR_LOG_PATH}</string>
</dict>
</plist>
"""
    LAUNCHD_PLIST.parent.mkdir(parents=True, exist_ok=True)
    LAUNCHD_PLIST.write_text(plist_content, encoding="utf-8")

    uid = os.getuid()
    subprocess.run(
        ["launchctl", "bootout", f"gui/{uid}/{LAUNCHD_LABEL}"],
        capture_output=True,
        check=False,
    )
    time.sleep(1.5)
    res = subprocess.run(
        ["launchctl", "bootstrap", f"gui/{uid}", str(LAUNCHD_PLIST)],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        print(f"launchctl bootstrap 失败：{res.stderr.strip() or res.stdout.strip()}", file=sys.stderr)
        return 1
    print(f"已安装并启动后台服务：{LAUNCHD_LABEL}")
    print(f"plist：{LAUNCHD_PLIST}")
    print(f"日志：{LOG_PATH}")
    return 0


def cmd_uninstall_launchd() -> int:
    uid = os.getuid()
    subprocess.run(
        ["launchctl", "bootout", f"gui/{uid}/{LAUNCHD_LABEL}"],
        capture_output=True,
        check=False,
    )
    if LAUNCHD_PLIST.is_file():
        LAUNCHD_PLIST.unlink()
    print(f"已停止并移除后台服务：{LAUNCHD_LABEL}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Local Agent Inbox daemon & CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init-config", help="Initialize ~/.agent-inbox/config.json")
    p_init.add_argument("--force", action="store_true")

    p_poll = sub.add_parser("poll-once", help="Run one sync pass for Lark and agently-mail")
    p_poll.add_argument("--seed", action="store_true", help="Seed baselines without emitting unread")

    sub.add_parser("daemon", help="Run persistent background daemon in foreground")
    sub.add_parser("status", help="Show daemon, channels, and unread status")

    p_list = sub.add_parser("list", help="List unread (or all) inbox messages")
    p_list.add_argument("--all", action="store_true")
    p_list.add_argument("--limit", type=int, default=20)

    p_show = sub.add_parser("show", help="Show full message JSON by uid")
    p_show.add_argument("uid")

    p_ack = sub.add_parser("ack", help="Mark messages as read")
    p_ack.add_argument("uids", nargs="*")
    p_ack.add_argument("--all", action="store_true")

    p_test = sub.add_parser("inject-test", help="Insert a synthetic unread message for verification")
    p_test.add_argument("--source", default="lark", choices=["lark", "agently_mail"])
    p_test.add_argument("--channel", default="私聊:张三")
    p_test.add_argument("--sender", default="张三")
    p_test.add_argument("--subject", default="")
    p_test.add_argument("--text", required=True)

    sub.add_parser("install-launchd", help="Install and start macOS LaunchAgent")
    sub.add_parser("uninstall-launchd", help="Stop and remove macOS LaunchAgent")
    sub.add_parser("open-ui", help="Open standalone Inbox Web UI in default browser")

    p_unj = sub.add_parser("unjudged", help="列出值守没有逐条判定的群消息，给做日结的助手读")
    p_unj.add_argument("--period", choices=["today", "week"], default="today")
    p_unj.add_argument("--limit", type=int, default=400)

    p_flag = sub.add_parser("flag", help="把消息标成「可能与你有关」")
    p_flag.add_argument("uids", nargs="+")
    p_flag.add_argument("--note", default="")

    p_ing = sub.add_parser("ingest", help="往一个只读的条目流来源里投条目（RSS、X、定时采集的结果等）")
    p_ing.add_argument("--source", required=True, help="来源 id，小写英文短名，如 rss、x")
    p_ing.add_argument("--label", default="", help="界面上显示的名字，第一次投时给")
    p_ing.add_argument("--file", default="-", help="条目数组的 JSON 文件，默认读标准输入")

    p_act = sub.add_parser("log-action", help="登记一件助手经手的事，显示在收件箱的经手记录里")
    p_act.add_argument("--kind", default="other", help="digest / collect / other 等")
    p_act.add_argument("--title", required=True)
    p_act.add_argument("--detail", default="")
    p_act.add_argument("--source", default="")
    p_act.add_argument("--link", default="")

    args = parser.parse_args()
    if args.cmd == "init-config":
        path = init_config(force=args.force)
        print(f"配置文件就绪：{path}")
        return 0
    if args.cmd == "poll-once":
        cfg = load_config()
        la, lerr = poll_lark_once(cfg, SyncMode.SEED if args.seed else SyncMode.MANUAL)
        ma, merr = poll_mail_list_once(cfg, seed_only=args.seed)
        print(f"飞书新增：{la}，邮件新增：{ma}")
        if lerr:
            print("飞书告警：" + "; ".join(lerr))
        if merr:
            print("邮件告警：" + merr)
        return 0
    if args.cmd == "daemon":
        return run_daemon()
    if args.cmd == "status":
        return cmd_status()
    if args.cmd == "list":
        return cmd_list(show_all=args.all, limit=args.limit)
    if args.cmd == "show":
        return cmd_show(args.uid)
    if args.cmd == "ack":
        if not args.all and not args.uids:
            print("请指定至少一个 uid，或传 --all。", file=sys.stderr)
            return 2
        return cmd_ack(args.uids, ack_all=args.all)
    if args.cmd == "ingest":
        return cmd_ingest(args.source, args.label, args.file)
    if args.cmd == "unjudged":
        return cmd_unjudged(args.period, args.limit)
    if args.cmd == "flag":
        return cmd_flag(args.uids, args.note)
    if args.cmd == "log-action":
        return cmd_log_action(args.kind, args.title, args.detail, args.source, args.link)
    if args.cmd == "inject-test":
        return cmd_inject_test(args.source, args.channel, args.sender, args.subject, args.text)
    if args.cmd == "install-launchd":
        return cmd_install_launchd()
    if args.cmd == "uninstall-launchd":
        return cmd_uninstall_launchd()
    if args.cmd == "open-ui":
        info = inbox_api._load_json_file(inbox_api.API_INFO_PATH, {})
        if not isinstance(info, dict) or not info.get("port") or not info.get("token"):
            print("本地 API 尚未启动，请先运行 `agent_inbox.py install-launchd`。", file=sys.stderr)
            return 1
        url = f"http://127.0.0.1:{info['port']}/?token={info['token']}"
        subprocess.run(["open", url], check=False)
        print(f"已在默认浏览器打开独立收件箱（127.0.0.1:{info['port']}）")
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
