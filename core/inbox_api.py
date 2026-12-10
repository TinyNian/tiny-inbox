#!/usr/bin/env python3
"""Local HTTP + SSE API server for Tiny Inbox.

Listens strictly on 127.0.0.1 with a random per-install token stored at
~/.agent-inbox/api.json (mode 0600). Consumed by the Antigravity Sidecar UI
plugin and reusable by standalone browsers / Claude Code / Codex adapters.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import inbox_avatars
import inbox_digest
import inbox_imap
import inbox_store
import inbox_profile
import inbox_sources
import inbox_threads

TIMEZONE = ZoneInfo("Asia/Shanghai")
SCRIPT_DIR = Path(__file__).resolve().parent
VAULT_ROOT = inbox_profile.workspace_root()
FAST_SEND_SCRIPT = SCRIPT_DIR / "lark_fast_send.py"
STAGING_TODO_PATH = inbox_profile.todo_file()
WATCHER_RULES_PATH = inbox_profile.RULES_PATH
WATCHER_PERSONA_PATH = inbox_profile.PERSONA_PATH
EVAL_CASES_PATH = inbox_profile.EVAL_CASES_PATH
# 独立网页端的界面文件，和 Antigravity 插件共用一套
PLUGIN_UI_DIR = SCRIPT_DIR.parent / "plugin" / "ui"

INBOX_DIR = Path.home() / ".agent-inbox"
MEDIA_DIR = INBOX_DIR / "media"
API_INFO_PATH = INBOX_DIR / "api.json"
STATE_PATH = INBOX_DIR / "state.json"
WATCHER_STATE_PATH = INBOX_DIR / "watcher_state.json"
CONFIG_PATH = INBOX_DIR / "config.json"
SHORTCUTS_PATH = INBOX_DIR / "shortcuts.json"

DEFAULT_SHORTCUTS: list[dict[str, str]] = [
    {
        "id": "draft_reply",
        "label": "起草本人回复",
        "skill": "",
        "prompt": "请阅读下面这条消息，按我本人平实简短的口吻帮我起草 2 版回复草稿，供我挑选后再决定是否发送（先不要发送）：",
    },
    {
        "id": "to_issue",
        "label": "转 GitHub Issue",
        "skill": "",
        "prompt": "请把下面这条消息里的需求或问题整理成一份 GitHub Issue 草案（标题、背景、期望结果），让我确认后再提交：",
    },
    {
        "id": "day_memo",
        "label": "记进今日备忘",
        "skill": "",
        "prompt": "请把下面这条消息的核心事实用一两句话记进我今天的备忘：",
    },
]

DEFAULT_PORT = 18765


class EventBroker:
    """Thread-safe SSE fan-out broker."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue[str]] = set()

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=64)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, event: str, data: dict[str, Any]) -> None:
        payload = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        with self._lock:
            dead: list[queue.Queue[str]] = []
            for q in self._subscribers:
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._subscribers.discard(q)


BROKER = EventBroker()


def publish_update(reason: str = "changed") -> None:
    try:
        counts = inbox_store.get_counts()
    except Exception:
        counts = {}
    BROKER.publish("inbox", {"reason": reason, "counts": counts, "ts": int(time.time())})


def _build_exec_env() -> dict[str, str]:
    env = os.environ.copy()
    env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
    env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"
    extra_paths = [
        str(Path.home() / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    parts = [p for p in env.get("PATH", "").split(":") if p]
    for p in reversed(extra_paths):
        if p not in parts:
            parts.insert(0, p)
    env["PATH"] = ":".join(parts)
    return env


def _load_json_file(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _append_todos_to_staging(messages: list[dict[str, Any]], note: str = "") -> list[str]:
    """note 不为空时用它当这条待办的标题（整段对话记成一件事时用），否则取消息原文。"""
    if not messages:
        return []
    STAGING_TODO_PATH.parent.mkdir(parents=True, exist_ok=True)
    today = datetime.now(TIMEZONE).strftime("%Y-%m-%d")
    if not STAGING_TODO_PATH.is_file():
        STAGING_TODO_PATH.write_text(
            f"---\ntitle: 飞书待办暂存清单\ntype: inbox-staging\nupdated: {today}\n---\n\n"
            "# 飞书待办暂存清单\n\n## 待确认事项\n\n## 已合并 / 已处理\n",
            encoding="utf-8",
        )

    content = STAGING_TODO_PATH.read_text(encoding="utf-8")
    added_uids: list[str] = []
    new_lines: list[str] = []
    ts = datetime.now(TIMEZONE).strftime("%m-%d %H:%M")

    for msg in messages:
        uid = str(msg.get("uid") or "")
        if not uid:
            continue
        if uid in content:
            added_uids.append(uid)
            continue
        channel = str(msg.get("channel") or msg.get("source") or "")
        sender = str(msg.get("sender_name") or "未知")
        summary = note.strip() or str(msg.get("task_summary") or "").strip()
        if not summary:
            subj = str(msg.get("subject") or "").strip()
            body = re.sub(r"\s+", " ", str(msg.get("content") or "")).strip()
            summary = f"{subj}：{body[:60]}" if subj else body[:80]
        new_lines.append(f"- [ ] [{ts}] {channel} · {sender}：{summary}（`{uid}`）")
        added_uids.append(uid)

    if new_lines:
        marker = "## 待确认事项"
        if marker in content:
            idx = content.index(marker) + len(marker)
            updated = content[:idx] + "\n" + "\n".join(new_lines) + content[idx:]
        else:
            updated = content.rstrip() + "\n\n## 待确认事项\n" + "\n".join(new_lines) + "\n"
        updated = re.sub(r"(?m)^updated:\s*\d{4}-\d{2}-\d{2}$", f"updated: {today}", updated)
        STAGING_TODO_PATH.write_text(updated, encoding="utf-8")

    if added_uids:
        inbox_store.mark_todo_added(added_uids, note=note.strip())
    return added_uids


def _mark_staging_done(uids: list[str], done: bool = True) -> int:
    """界面上勾掉或恢复一条待办时，把暂存清单里带这个 uid 的那一行同步成 [x] 或 [ ]。"""
    clean = [u for u in uids if u]
    if not clean or not STAGING_TODO_PATH.is_file():
        return 0
    lines = STAGING_TODO_PATH.read_text(encoding="utf-8").split("\n")
    src, dst = ("- [ ]", "- [x]") if done else ("- [x]", "- [ ]")
    changed = 0
    for i, line in enumerate(lines):
        if line.startswith(src) and any(f"`{u}`" in line for u in clean):
            lines[i] = dst + line[len(src) :]
            changed += 1
    if changed:
        STAGING_TODO_PATH.write_text("\n".join(lines), encoding="utf-8")
    return changed


def _sync_legacy_jsonl_ack(uids: list[str] | None = None, ack_all: bool = False, acked: bool = True) -> None:
    """Keep legacy inbox.jsonl acked flag in sync for Claude Code hook compatibility."""
    jsonl_path = INBOX_DIR / "inbox.jsonl"
    if not jsonl_path.is_file():
        return
    uid_set = set(uids or [])
    try:
        items: list[dict[str, Any]] = []
        changed = False
        with jsonl_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and obj.get("uid"):
                    if ack_all or obj["uid"] in uid_set:
                        if bool(obj.get("acked")) != acked:
                            obj["acked"] = acked
                            changed = True
                    items.append(obj)
        if changed:
            tmp = jsonl_path.with_suffix(f".jsonl.api.{os.getpid()}")
            tmp.write_text("\n".join(json.dumps(it, ensure_ascii=False) for it in items) + "\n", encoding="utf-8")
            with contextlib.suppress(OSError):
                os.chmod(tmp, 0o600)
            tmp.replace(jsonl_path)
    except OSError:
        pass


def _format_lark_send_error(parsed: dict[str, Any], raw: str) -> str:
    resp = parsed.get("response")
    if isinstance(resp, dict):
        err_obj = resp.get("error")
        if isinstance(err_obj, dict):
            subtype = str(err_obj.get("subtype") or "").strip()
            msg = str(err_obj.get("message") or "").strip()
            hint = str(err_obj.get("hint") or "").strip()
            code = err_obj.get("code")
            if subtype == "missing_scope" or "missing required scope" in msg.lower():
                m = re.search(r"missing required scope(?:\(s\))?:\s*(.+)$", msg, re.IGNORECASE)
                scopes = m.group(1).strip() if m else ""
                if scopes:
                    return (
                        f"缺少飞书权限 {scopes}，请在终端运行："
                        f'lark-cli auth login --scope "{scopes}" 完成授权后重试'
                    )
            parts: list[str] = []
            if msg:
                parts.append(f"{msg}（code={code}）" if code is not None else msg)
            elif code is not None:
                parts.append(f"错误码 {code}")
            if hint:
                parts.append(hint)
            if parts:
                return "；".join(parts)[:600]
        elif isinstance(err_obj, str) and err_obj.strip():
            return err_obj.strip()[:600]

    top_err = parsed.get("error")
    if isinstance(top_err, str) and top_err.strip():
        return top_err.strip()[:600]

    fallback = resp if isinstance(resp, str) and resp.strip() else raw
    return str(fallback or "未知错误").strip()[:600]


def ensure_media_for_messages(uids: list[str]) -> dict[str, list[str]]:
    """把这些消息里的图片下载到本机，返回每条消息的图片文件路径。交给新会话的 agent 读图用。"""
    out: dict[str, list[str]] = {}
    for msg in inbox_store.get_messages_by_uids(uids):
        if msg.get("source") != "lark":
            continue
        keys = inbox_threads.parse_content(str(msg.get("msg_type") or ""), str(msg.get("content") or "")).get("images") or []
        mid = str(msg.get("message_id") or "")
        paths: list[str] = []
        for key in keys[:12]:
            data, _mime, _err = fetch_lark_image_bytes(mid, key, channel=str(msg.get("channel") or ""))
            if not data:
                continue
            hit = next((p for p in sorted(MEDIA_DIR.glob(f"{key}.*")) if p.is_file() and p.stat().st_size > 0), None)
            if hit:
                paths.append(str(hit))
        if keys:
            out[str(msg["uid"])] = paths
    return out


def send_reply_for_message(uid: str, body: str, identity: str = "user", quote: bool = False) -> dict[str, Any]:
    msg = inbox_store.get_message_detail(uid)
    if not msg:
        return {"ok": False, "error": "找不到该消息"}
    text = body.strip()
    if not text:
        return {"ok": False, "error": "回复内容不能为空"}

    source = str(msg.get("source") or "")
    channel = str(msg.get("channel") or "")
    env = _build_exec_env()

    if source == "lark":
        eff_identity = "bot" if identity == "bot" else "user"
        if channel.startswith("私聊助手:"):
            eff_identity = "bot"
        elif channel.startswith("私聊:"):
            # 同事私聊 主人 本人时强制使用 主人 本人身份
            eff_identity = "user"

        chat_id = str(msg.get("chat_id") or "").strip()
        message_id = str(msg.get("message_id") or "").strip()
        if quote:
            if not message_id.startswith("om_"):
                return {"ok": False, "error": f"无效的飞书消息 ID：{message_id}"}
            target_args = ["--reply", message_id]
        elif chat_id.startswith("oc_"):
            target_args = ["--to", chat_id]
        elif message_id.startswith("om_"):
            target_args = ["--reply", message_id]
        else:
            return {"ok": False, "error": f"缺少可用的飞书会话 ID 或消息 ID：{chat_id or message_id}"}

        proc = subprocess.run(
            [
                sys.executable,
                str(FAST_SEND_SCRIPT),
                "--as",
                eff_identity,
                *target_args,
                "--text",
                text,
                "--force-resend",
            ],
            cwd=str(VAULT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        raw = (proc.stdout or "").strip() or (proc.stderr or "").strip()
        parsed: dict[str, Any] = {}
        start = raw.find("{")
        if start >= 0:
            with contextlib.suppress(json.JSONDecodeError):
                parsed = json.loads(raw[start:])
        if proc.returncode != 0 or not parsed.get("ok"):
            err = _format_lark_send_error(parsed, raw)
            return {"ok": False, "error": f"飞书发送失败：{err}"}

        ext_ids = parsed.get("message_ids") or []
        ext_id = str(ext_ids[0]) if ext_ids else ""
        label = inbox_profile.named("助手（手动代发）" if eff_identity == "bot" else "主人")
        rec = inbox_store.add_reply_record(
            parent_uid=uid,
            identity=eff_identity,
            sender_label=label,
            body=text,
            external_id=ext_id,
            status="sent",
            mark_acked=True,
        )
        _sync_legacy_jsonl_ack([uid], acked=True)
        publish_update("reply_sent")
        return {"ok": True, "reply": rec, "identity": eff_identity, "quote": bool(quote)}

    if source == "agently_mail":
        cfg = _load_json_file(CONFIG_PATH, {})
        mail_bin = str((cfg.get("agently_mail") or {}).get("bin") or "agently-cli")
        msg_id = str(msg.get("message_id") or "")
        if not msg_id:
            return {"ok": False, "error": "缺少 agent.qq.com 邮件 ID"}
        proc = subprocess.run(
            [mail_bin, "message", "+reply", "--id", msg_id, "--body", text, "--confirmed"],
            cwd=str(VAULT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        raw = (proc.stdout or "").strip() or (proc.stderr or "").strip()
        parsed = {}
        start = raw.find("{")
        if start >= 0:
            with contextlib.suppress(json.JSONDecodeError):
                parsed = json.loads(raw[start:])
        if proc.returncode != 0 or (parsed and parsed.get("ok") is False):
            err = str((parsed.get("error") or {}).get("message") if isinstance(parsed.get("error"), dict) else raw)[:280]
            return {"ok": False, "error": f"邮件回复失败：{err}"}
        rec = inbox_store.add_reply_record(
            parent_uid=uid,
            identity="user",
            sender_label=inbox_profile.named("主人（agent.qq.com）"),
            body=text,
            status="sent",
            mark_acked=True,
        )
        _sync_legacy_jsonl_ack([uid], acked=True)
        publish_update("reply_sent")
        return {"ok": True, "reply": rec, "identity": "user"}

    if source in {"imap_mail", "gmail_agy"}:
        acc_id = str(msg.get("chat_id") or "")
        if source == "gmail_agy" and not acc_id:
            # Try matching configured IMAP account by email address
            acc_email = str(msg.get("account") or "").lower()
            for acc in inbox_imap.load_accounts(ensure_default=True):
                if str(acc.get("email") or "").lower() == acc_email:
                    acc_id = str(acc["id"])
                    break
        if not acc_id:
            return {
                "ok": False,
                "error": "该 Gmail 尚未配置 SMTP 应用密码；可在右上角「邮箱配置」填入应用密码，或点「新建会话处理」由 Antigravity 回复。",
            }
        res = inbox_imap.send_smtp_reply(
            account_id=acc_id,
            to_email=str(msg.get("sender_email") or msg.get("sender_id") or ""),
            subject=str(msg.get("subject") or "(无主题)"),
            body=text,
            in_reply_to=str(msg.get("message_id") or ""),
        )
        if not res.get("ok"):
            return {"ok": False, "error": f"SMTP 发送失败：{res.get('error')}"}
        rec = inbox_store.add_reply_record(
            parent_uid=uid,
            identity="user",
            sender_label=inbox_profile.named(f"主人（{msg.get('account') or '邮箱'}）"),
            body=text,
            status="sent",
            mark_acked=True,
        )
        publish_update("reply_sent")
        return {"ok": True, "reply": rec, "identity": "user"}

    return {"ok": False, "error": f"暂不支持回复来源：{source}"}


def _decode_gmail_b64(data: str) -> str:
    import base64

    if not data:
        return ""
    padded = data + "=" * ((4 - len(data) % 4) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="replace")
    except Exception:
        return ""


def _extract_gmail_payload_body(payload: dict[str, Any]) -> tuple[str, list[str]]:
    text_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[str] = []

    def walk(node: dict[str, Any]) -> None:
        if not isinstance(node, dict):
            return
        fname = str(node.get("filename") or "").strip()
        if fname:
            attachments.append(fname)
        mime = str(node.get("mimeType") or "").lower()
        body_obj = node.get("body") if isinstance(node.get("body"), dict) else {}
        data = str(body_obj.get("data") or "")
        if data:
            decoded = _decode_gmail_b64(data).strip()
            if decoded:
                if mime == "text/plain":
                    text_parts.append(decoded)
                elif mime == "text/html":
                    html_parts.append(decoded)
        for child in node.get("parts") or []:
            walk(child)

    walk(payload)
    body = "\n\n".join(text_parts).strip()
    if not body and html_parts:
        parser = inbox_imap._HTMLText()
        with contextlib.suppress(Exception):
            parser.feed(html_parts[0])
            parser.close()
        body = parser.get_text()
    return body, attachments[:10]


def ingest_gmail_records(records: list[dict[str, Any]], account: str = "gmail") -> int:
    import email.utils
    import html as html_lib

    normalized: list[dict[str, Any]] = []
    for raw in records:
        if not isinstance(raw, dict):
            continue
        mid = str(raw.get("id") or raw.get("message_id") or "").strip()
        if not mid:
            continue

        # Support both Gmail REST API Message objects (payload.headers/parts) and flat dicts
        payload = raw.get("payload") if isinstance(raw.get("payload"), dict) else {}
        hdr_map: dict[str, str] = {}
        for h in payload.get("headers") or []:
            if isinstance(h, dict) and h.get("name"):
                hdr_map[str(h["name"]).lower()] = str(h.get("value") or "")

        sender = str(hdr_map.get("from") or raw.get("from") or raw.get("sender_name") or "未知发件人").strip()
        display_name, sender_email = email.utils.parseaddr(sender)
        sender_name = display_name.strip().strip('"') or sender_email or sender

        subject = str(hdr_map.get("subject") or raw.get("subject") or "(无主题)").strip()
        rfc_msg_id = str(hdr_map.get("message-id") or mid).strip()

        body = ""
        attachments: list[str] = []
        if payload:
            body, attachments = _extract_gmail_payload_body(payload)
        if not body:
            body = html_lib.unescape(str(raw.get("body") or raw.get("snippet") or raw.get("content") or "(无正文内容)")).strip()
        body = re.sub(r"<!--[\s\S]*?-->", " ", body).strip()
        if not attachments and isinstance(raw.get("attachments"), list):
            attachments = [str(a) for a in raw["attachments"]]

        recv_ts = time.time()
        sent_at = inbox_store.now_str()[:16]
        if raw.get("internalDate"):
            with contextlib.suppress(ValueError, TypeError):
                recv_ts = int(str(raw["internalDate"])) / 1000.0
                sent_at = datetime.fromtimestamp(recv_ts, tz=TIMEZONE).strftime("%Y-%m-%d %H:%M")
        elif hdr_map.get("date") or raw.get("date"):
            with contextlib.suppress(Exception):
                dt = email.utils.parsedate_to_datetime(hdr_map.get("date") or str(raw.get("date")))
                if dt is not None:
                    dt = dt.astimezone(TIMEZONE) if dt.tzinfo else dt.replace(tzinfo=TIMEZONE)
                    recv_ts = dt.timestamp()
                    sent_at = dt.strftime("%Y-%m-%d %H:%M")

        labels = raw.get("labelIds") if isinstance(raw.get("labelIds"), list) else None
        if labels is not None:
            is_acked = "UNREAD" not in labels
        else:
            is_acked = bool(raw.get("acked", False))

        normalized.append(
            {
                "uid": f"gmail:{account}:{mid}",
                "source": "gmail_agy",
                "account": account,
                "channel": f"Gmail · {account}",
                "chat_id": "",
                "message_id": rfc_msg_id,
                "sender_name": sender_name,
                "sender_id": sender_email or sender_name,
                "sender_email": sender_email,
                "subject": subject,
                "content": body[:16000],
                "msg_type": "email",
                "attachments": attachments,
                "sent_at": sent_at,
                "received_ts": recv_ts,
                "acked": is_acked,
                "via": "antigravity_gmail",
            }
        )
    added = inbox_store.upsert_messages(normalized)
    if added:
        publish_update("gmail_ingested")
    return added


_MEDIA_LOCK = threading.Lock()
_SAFE_MID_RE = re.compile(r"^om_[A-Za-z0-9_-]{6,128}$")
_SAFE_IMG_KEY_RE = re.compile(r"^img_[A-Za-z0-9_-]{6,128}$")
_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}


def fetch_lark_image_bytes(message_id: str, file_key: str, channel: str = "") -> tuple[bytes | None, str, str]:
    """Download and cache a Feishu image resource via lark-cli.

    Returns (bytes_or_none, mime_type, error_message).
    """
    if not _SAFE_MID_RE.match(message_id) or not _SAFE_IMG_KEY_RE.match(file_key):
        return None, "", "无效的消息 ID 或图片标识"

    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(MEDIA_DIR, 0o700)

    def _find_cached() -> Path | None:
        for ext in _MIME_BY_EXT:
            cand = MEDIA_DIR / f"{file_key}{ext}"
            if cand.is_file() and cand.stat().st_size > 0:
                return cand
        return None

    cached = _find_cached()
    if cached:
        return cached.read_bytes(), _MIME_BY_EXT.get(cached.suffix.lower(), "image/png"), ""

    with _MEDIA_LOCK:
        cached = _find_cached()
        if cached:
            return cached.read_bytes(), _MIME_BY_EXT.get(cached.suffix.lower(), "image/png"), ""

        tmp_dir = Path("/tmp/tiny-inbox-media")
        tmp_dir.mkdir(parents=True, exist_ok=True)
        identities = ("bot", "user") if channel.startswith("私聊助手:") else ("user", "bot")
        env = _build_exec_env()
        last_err = ""

        for ident in identities:
            out_stem = f"{file_key}_{os.getpid()}_{ident}"
            proc = subprocess.run(
                [
                    "lark-cli",
                    "im",
                    "+messages-resources-download",
                    "--as",
                    ident,
                    "--message-id",
                    message_id,
                    "--file-key",
                    file_key,
                    "--type",
                    "image",
                    "--output",
                    f"./{out_stem}",
                ],
                cwd=str(tmp_dir),
                env=env,
                capture_output=True,
                text=True,
                timeout=25,
                check=False,
            )
            raw = (proc.stdout or "").strip() or (proc.stderr or "").strip()
            parsed: dict[str, Any] = {}
            start = raw.find("{")
            if start >= 0:
                with contextlib.suppress(json.JSONDecodeError):
                    parsed = json.loads(raw[start:])
            saved = str(((parsed.get("data") or {}).get("saved_path")) or "").strip()
            if proc.returncode == 0 and saved and Path(saved).is_file():
                src_path = Path(saved)
                ext = src_path.suffix.lower() if src_path.suffix.lower() in _MIME_BY_EXT else ".png"
                dst_path = MEDIA_DIR / f"{file_key}{ext}"
                data = src_path.read_bytes()
                tmp_dst = dst_path.with_suffix(ext + f".tmp.{os.getpid()}")
                tmp_dst.write_bytes(data)
                with contextlib.suppress(OSError):
                    os.chmod(tmp_dst, 0o600)
                tmp_dst.replace(dst_path)
                with contextlib.suppress(OSError):
                    src_path.unlink()
                return data, _MIME_BY_EXT.get(ext, "image/png"), ""
            last_err = str(parsed.get("error") or raw)[:200]

        return None, "", last_err or "飞书图片下载失败"


def load_shortcuts() -> list[dict[str, str]]:
    if not SHORTCUTS_PATH.is_file():
        return list(DEFAULT_SHORTCUTS)
    raw = _load_json_file(SHORTCUTS_PATH, DEFAULT_SHORTCUTS)
    if not isinstance(raw, list) or not raw:
        return list(DEFAULT_SHORTCUTS)
    return [x for x in raw if isinstance(x, dict) and x.get("label") and x.get("prompt")]


def save_shortcuts(items: list[dict[str, Any]]) -> list[dict[str, str]]:
    clean: list[dict[str, str]] = []
    for idx, it in enumerate(items):
        if not isinstance(it, dict):
            continue
        label = str(it.get("label") or "").strip()
        prompt = str(it.get("prompt") or "").strip()
        if not label or not prompt:
            continue
        clean.append(
            {
                "id": str(it.get("id") or f"sc_{idx + 1}").strip(),
                "label": label[:24],
                "skill": str(it.get("skill") or "").strip()[:40],
                "prompt": prompt[:600],
            }
        )
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    tmp = SHORTCUTS_PATH.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(tmp, 0o600)
    tmp.replace(SHORTCUTS_PATH)
    return clean


def append_eval_case_md(fb: dict[str, Any]) -> None:
    EVAL_CASES_PATH.parent.mkdir(parents=True, exist_ok=True)
    today = datetime.now(TIMEZONE).strftime("%Y-%m-%d")
    if not EVAL_CASES_PATH.is_file():
        EVAL_CASES_PATH.write_text(
            f"---\ntitle: 助手值守原话纠偏用例库\ntype: watcher-eval-cases\nupdated: {today}\n---\n\n"
            "# 助手值守原话纠偏用例库\n\n"
            "> 流程：记下用户/同事原话 → 修改人格或规则 → 开空白对话用原话实测通过后才勾选关单。\n\n"
            "## 待改进与重测\n\n",
            encoding="utf-8",
        )
    kind_labels = {
        "should_not_reply": "不该自动回复",
        "reply_quality": "回复口吻/内容不佳",
        "missed_task": "漏记待办",
        "false_task": "误记待办",
    }
    klabel = kind_labels.get(str(fb.get("kind") or ""), str(fb.get("kind") or "纠偏"))
    orig = re.sub(r"\s+", " ", str(fb.get("original_text") or "")).strip()[:220]
    bot_r = re.sub(r"\s+", " ", str(fb.get("bot_reply_text") or "")).strip()[:160]
    entry_lines = [
        f"- [ ] **#{fb.get('id')} [{klabel}]** `{fb.get('created_at', '')[:16]}` · {fb.get('channel')} · {fb.get('sender_name')}",
        f"  - 原话：{orig}",
    ]
    if bot_r:
        entry_lines.append(f"  - 当时助手回复：{bot_r}")
    entry_lines.append(f"  - 期望行为：{fb.get('expected') or '待补充'}")
    entry = "\n".join(entry_lines) + "\n"

    content = EVAL_CASES_PATH.read_text(encoding="utf-8")
    marker = "## 待改进与重测"
    if marker in content:
        idx = content.index(marker) + len(marker)
        updated = content[:idx] + "\n" + entry + content[idx:]
    else:
        updated = content.rstrip() + "\n\n" + entry
    updated = re.sub(r"(?m)^updated:\s*\d{4}-\d{2}-\d{2}$", f"updated: {today}", updated)
    EVAL_CASES_PATH.write_text(updated, encoding="utf-8")


def launch_external_harness(target: str, prompt: str) -> dict[str, Any]:
    """Launch Claude Code, Codex, or Antigravity CLI with a prompt in macOS Terminal."""
    t = target.strip().lower()
    if t not in {"claude", "codex", "agy"}:
        return {"ok": False, "error": f"不支持的目标宿主：{target}"}
    prompt_dir = INBOX_DIR / "prompts"
    prompt_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(prompt_dir, 0o700)
    pfile = prompt_dir / f"launch_{int(time.time() * 1000)}.txt"
    pfile.write_text(prompt, encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(pfile, 0o600)

    if t == "claude":
        shell_cmd = f'cd "{VAULT_ROOT}" && claude "$(cat "{pfile}")"'
    elif t == "codex":
        shell_cmd = f'cd "{VAULT_ROOT}" && codex "$(cat "{pfile}")"'
    else:
        shell_cmd = f'cd "{VAULT_ROOT}" && agy --project "{VAULT_ROOT}" -p "$(cat "{pfile}")"'

    osa = f'tell application "Terminal"\nactivate\ndo script {json.dumps(shell_cmd)}\nend tell'
    proc = subprocess.run(["osascript", "-e", osa], capture_output=True, text=True, timeout=10, check=False)
    if proc.returncode != 0:
        return {"ok": False, "error": (proc.stderr or proc.stdout).strip()[:200] or "拉起终端失败"}
    return {"ok": True, "target": t, "prompt_file": str(pfile)}


def make_handler(token: str, sync_callback: Callable[[], dict[str, Any]] | None = None):
    class InboxAPIHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # Keep daemon log quiet unless error
            return

        def _send_json(self, payload: Any, status: int = 200) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_static(self, file_path: Path, content_type: str) -> None:
            if not file_path.is_file():
                self._send_json({"error": "Not found"}, 404)
                return
            data = file_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def _check_auth(self, parsed: urllib.parse.ParseResult) -> bool:
            if not token:
                return True
            hdr = self.headers.get("X-Inbox-Token") or ""
            if hdr == token:
                return True
            qs = urllib.parse.parse_qs(parsed.query)
            if (qs.get("token") or [""])[0] == token:
                return True
            return False

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 2 * 1024 * 1024))
            if not raw:
                return {}
            obj = json.loads(raw.decode("utf-8"))
            return obj if isinstance(obj, dict) else {}

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            # Standalone Web UI static assets (no user data; all /api/* require token)
            if path == "/preload.js":
                raw = b"// standalone mode: no host preload\n"
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            static_map = {
                "/": ("index.html", "text/html; charset=utf-8"),
                "/index.html": ("index.html", "text/html; charset=utf-8"),
                "/styles.css": ("styles.css", "text/css; charset=utf-8"),
                "/app.js": ("app.js", "application/javascript; charset=utf-8"),
                "/core.js": ("core.js", "application/javascript; charset=utf-8"),
                "/core.css": ("core.css", "text/css; charset=utf-8"),
            }
            if path in static_map:
                fname, ctype = static_map[path]
                self._send_static(PLUGIN_UI_DIR / fname, ctype)
                return

            if not self._check_auth(parsed):
                self._send_json({"error": "unauthorized"}, 401)
                return

            if path == "/api/health":
                state = _load_json_file(STATE_PATH, {})
                watcher_state = _load_json_file(WATCHER_STATE_PATH, {})
                rules = _load_json_file(WATCHER_RULES_PATH, {})
                counts = inbox_store.get_counts()
                self._send_json(
                    {
                        "ok": True,
                        "pid": os.getpid(),
                        "counts": counts,
                        "channels": state.get("health") or {},
                        "watcher": {
                            "state": watcher_state,
                            "model": ((rules.get("runner") or {}).get("model") or ""),
                            "runner": ((rules.get("runner") or {}).get("type") or "agy"),
                            "persona_file": rules.get("persona_file") or "",
                        },
                        "mail_accounts": inbox_imap.list_accounts_safe(),
                        "providers": inbox_imap.PROVIDER_PRESETS,
                    }
                )
                return

            if path == "/api/threads":
                search = (qs.get("q") or [""])[0]
                self._send_json({"ok": True, **inbox_threads.query_threads(search=search)})
                return

            if path == "/api/thread":
                tid = (qs.get("id") or [""])[0]
                try:
                    limit = int((qs.get("limit") or ["0"])[0] or 0) or inbox_threads.PAGE_SIZE
                    before = float((qs.get("before") or ["0"])[0] or 0)
                except ValueError:
                    limit, before = inbox_threads.PAGE_SIZE, 0.0
                around = (qs.get("around") or [""])[0]
                thread = inbox_threads.get_thread(tid, limit=limit, before_ts=before or None, around_uid=around)
                if not thread:
                    self._send_json({"ok": False, "error": "这段对话已经不在收件箱里了"}, 404)
                    return
                self._send_json({"ok": True, "thread": thread})
                return

            if path == "/api/sources":
                self._send_json({"ok": True, "sources": inbox_sources.listing(), "profile": inbox_threads.profile()})
                return

            if path == "/api/today":
                period = (qs.get("period") or ["today"])[0]
                self._send_json(inbox_threads.build_today(period=period))
                return

            if path == "/api/messages":
                filter_mode = (qs.get("filter") or ["unread"])[0]
                search = (qs.get("q") or [""])[0]
                limit = int((qs.get("limit") or ["80"])[0] or 80)
                offset = int((qs.get("offset") or ["0"])[0] or 0)
                data = inbox_store.query_messages(filter_mode=filter_mode, search=search, limit=limit, offset=offset)
                self._send_json({"ok": True, **data})
                return

            if path.startswith("/api/messages/"):
                uid = urllib.parse.unquote(path[len("/api/messages/") :])
                detail = inbox_store.get_message_detail(uid)
                if not detail:
                    self._send_json({"ok": False, "error": "消息不存在"}, 404)
                    return
                self._send_json({"ok": True, "message": detail})
                return

            if path.startswith("/api/media/lark/"):
                rest = path[len("/api/media/lark/") :].strip("/")
                parts = rest.split("/", 1)
                if len(parts) != 2:
                    self._send_json({"ok": False, "error": "invalid media path"}, 400)
                    return
                mid, fkey = urllib.parse.unquote(parts[0]), urllib.parse.unquote(parts[1])
                channel = (qs.get("channel") or [""])[0]
                img_bytes, mime, err = fetch_lark_image_bytes(mid, fkey, channel=channel)
                if not img_bytes:
                    self._send_json({"ok": False, "error": err or "not found"}, 404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(img_bytes)))
                self.send_header("Cache-Control", "private, max-age=86400")
                self.end_headers()
                self.wfile.write(img_bytes)
                return

            if path.startswith("/api/media/lark-b64/"):
                import base64

                rest = path[len("/api/media/lark-b64/") :].strip("/")
                parts = rest.split("/", 1)
                if len(parts) != 2:
                    self._send_json({"ok": False, "error": "invalid media path"}, 400)
                    return
                mid, fkey = urllib.parse.unquote(parts[0]), urllib.parse.unquote(parts[1])
                channel = (qs.get("channel") or [""])[0]
                img_bytes, mime, err = fetch_lark_image_bytes(mid, fkey, channel=channel)
                if not img_bytes:
                    self._send_json({"ok": False, "error": err or "not found"}, 404)
                    return
                b64 = base64.b64encode(img_bytes).decode("ascii")
                self._send_json({"ok": True, "mime": mime, "data_url": f"data:{mime};base64,{b64}"})
                return

            if path == "/api/avatar":
                key = (qs.get("key") or [""])[0].strip()
                name = (qs.get("name") or [""])[0].strip()
                if not key:
                    self._send_json({"ok": False, "error": "missing key"}, 400)
                    return
                img_bytes, mime = inbox_avatars.get_avatar_bytes(key, name=name)
                if not img_bytes:
                    self._send_json({"ok": False, "error": "not found"}, 404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(img_bytes)))
                self.send_header("Cache-Control", "private, max-age=86400")
                self.end_headers()
                self.wfile.write(img_bytes)
                return

            if path == "/api/digest":
                period = (qs.get("period") or ["today"])[0]
                self._send_json(inbox_digest.build_digest(period=period))
                return

            if path == "/api/avatars/batch":
                clean_items = [{"key": k, "name": ""} for k in (qs.get("key") or [])[:120] if k]
                avatars = inbox_avatars.resolve_avatars_batch(clean_items)
                self._send_json({"ok": True, "avatars": avatars})
                return

            if path == "/api/shortcuts":
                self._send_json({"ok": True, "shortcuts": load_shortcuts()})
                return

            if path == "/api/feedback":
                status = (qs.get("status") or ["open"])[0]
                self._send_json({"ok": True, "items": inbox_store.list_feedback(status=status)})
                return

            if path == "/api/watcher/config":
                rules = _load_json_file(WATCHER_RULES_PATH, {})
                persona = WATCHER_PERSONA_PATH.read_text(encoding="utf-8") if WATCHER_PERSONA_PATH.is_file() else ""
                self._send_json(
                    {
                        "ok": True,
                        "rules": rules,
                        "persona": persona,
                        "open_feedback": len(inbox_store.list_feedback("open")),
                    }
                )
                return

            if path == "/api/mail-accounts":
                self._send_json(
                    {
                        "ok": True,
                        "accounts": inbox_imap.list_accounts_safe(),
                        "providers": inbox_imap.PROVIDER_PRESETS,
                    }
                )
                return

            if path == "/api/events":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                q = BROKER.subscribe()
                try:
                    init_payload = f"event: ready\ndata: {json.dumps({'counts': inbox_store.get_counts()}, ensure_ascii=False)}\n\n"
                    self.wfile.write(init_payload.encode("utf-8"))
                    self.wfile.flush()
                    while True:
                        try:
                            msg = q.get(timeout=20.0)
                            self.wfile.write(msg.encode("utf-8"))
                            self.wfile.flush()
                        except queue.Empty:
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    BROKER.unsubscribe(q)
                return

            self._send_json({"ok": False, "error": "Not found"}, 404)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if not self._check_auth(parsed):
                self._send_json({"ok": False, "error": "unauthorized"}, 401)
                return

            try:
                body = self._read_json_body()
            except Exception as exc:
                self._send_json({"ok": False, "error": f"无效 JSON：{exc}"}, 400)
                return

            if path == "/api/messages/ack":
                ack_all = bool(body.get("all"))
                acked = bool(body.get("acked", True))
                uids = body.get("uids") if isinstance(body.get("uids"), list) else []
                changed = inbox_store.set_acked(uids=uids, ack_all=ack_all, acked=acked)
                _sync_legacy_jsonl_ack(uids=uids, ack_all=ack_all, acked=acked)
                publish_update("acked")
                self._send_json({"ok": True, "changed": changed, "counts": inbox_store.get_counts()})
                return

            if path == "/api/messages/archive":
                uids = body.get("uids") if isinstance(body.get("uids"), list) else []
                archived = bool(body.get("archived", True))
                changed = inbox_store.set_archived(uids=uids, archived=archived)
                if archived:
                    _sync_legacy_jsonl_ack(uids=uids, acked=True)
                publish_update("archived")
                self._send_json({"ok": True, "changed": changed, "counts": inbox_store.get_counts()})
                return

            if path == "/api/threads/ack":
                tid = str(body.get("id") or "").strip()
                acked = bool(body.get("acked", True))
                if acked:
                    uids = inbox_threads.thread_uids(tid, unread_only=True)
                else:
                    # 标为未读只动最新一条，红点数字加一
                    uids = inbox_threads.thread_uids(tid)[-1:]
                changed = inbox_store.set_acked(uids=uids, acked=acked) if uids else 0
                if uids:
                    _sync_legacy_jsonl_ack(uids=uids, acked=acked)
                    publish_update("acked")
                self._send_json({"ok": True, "changed": changed, "counts": inbox_store.get_counts()})
                return

            if path == "/api/threads/archive":
                tid = str(body.get("id") or "").strip()
                archived = bool(body.get("archived", True))
                uids = inbox_threads.thread_uids(tid, include_archived=not archived)
                changed = inbox_store.set_archived(uids=uids, archived=archived) if uids else 0
                if uids:
                    if archived:
                        _sync_legacy_jsonl_ack(uids=uids, acked=True)
                    publish_update("archived")
                self._send_json({"ok": True, "changed": changed, "counts": inbox_store.get_counts()})
                return

            if path == "/api/todos/done":
                uids = [str(u) for u in body.get("uids") or [] if u] if isinstance(body.get("uids"), list) else []
                done = bool(body.get("done", True))
                changed = inbox_store.set_todo_done(uids, done=done)
                _mark_staging_done(uids, done=done)
                publish_update("todo_done")
                self._send_json({"ok": True, "changed": changed, "counts": inbox_store.get_counts()})
                return

            if path == "/api/messages/triage":
                # 改判定：{"uids": [...], "triage": "dismissed" | "maybe_related", "note": "为什么可能有关"}
                uids = [str(u) for u in body.get("uids") or [] if u] if isinstance(body.get("uids"), list) else []
                triage = str(body.get("triage") or "").strip()
                if triage not in {"dismissed", "maybe_related"}:
                    self._send_json({"ok": False, "error": "triage 只能是 dismissed 或 maybe_related"}, 400)
                    return
                changed = inbox_store.set_triage(uids, triage, maybe_note=str(body.get("note") or "").strip()[:200])
                publish_update("triage")
                self._send_json({"ok": True, "changed": changed, "counts": inbox_store.get_counts()})
                return

            if path == "/api/ingest":
                # 往一个只读的条目流来源里投条目：{"source": "rss", "label": "订阅", "items": [{"id", "channel", "title", "text", "url", "author", "ts"}]}
                items = body.get("items") if isinstance(body.get("items"), list) else []
                try:
                    res = inbox_sources.ingest(str(body.get("source") or "").strip(), items, label=str(body.get("label") or "").strip())
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                    return
                if res.get("added"):
                    publish_update("ingest")
                self._send_json({**res, "counts": inbox_store.get_counts()})
                return

            if path == "/api/actions":
                # 助手登记一件自己经手的事：{"kind": "digest", "title": "整理了今天的日结", "detail": "...", "source": "...", "link": "..."}
                title = str(body.get("title") or "").strip()
                if not title:
                    self._send_json({"ok": False, "error": "缺少 title"}, 400)
                    return
                action_id = inbox_store.add_action(
                    kind=str(body.get("kind") or "other").strip(),
                    title=title,
                    detail=str(body.get("detail") or ""),
                    source=str(body.get("source") or ""),
                    ref_uid=str(body.get("ref_uid") or ""),
                    link=str(body.get("link") or ""),
                )
                publish_update("action")
                self._send_json({"ok": True, "id": action_id})
                return

            if path == "/api/messages/reply":
                uid = str(body.get("uid") or "").strip()
                text = str(body.get("body") or "").strip()
                identity = str(body.get("identity") or "user").strip()
                quote = bool(body.get("quote", False))
                res = send_reply_for_message(uid=uid, body=text, identity=identity, quote=quote)
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            if path == "/api/media/ensure":
                uids = [str(u) for u in body.get("uids") or [] if isinstance(u, str)][:20]
                self._send_json({"ok": True, "files": ensure_media_for_messages(uids)})
                return

            if path == "/api/messages/todo":
                uids = body.get("uids") if isinstance(body.get("uids"), list) else []
                msgs = inbox_store.get_messages_by_uids(uids)
                added = _append_todos_to_staging(msgs, note=str(body.get("note") or ""))
                publish_update("todo_added")
                self._send_json({"ok": True, "added": added, "path": str(STAGING_TODO_PATH), "counts": inbox_store.get_counts()})
                return

            if path == "/api/messages/link-session":
                uids = body.get("uids") if isinstance(body.get("uids"), list) else []
                conv_id = str(body.get("conversation_id") or "").strip()
                changed = inbox_store.link_conversation(uids=uids, conversation_id=conv_id)
                _sync_legacy_jsonl_ack(uids=uids, acked=True)
                publish_update("session_linked")
                self._send_json({"ok": True, "changed": changed})
                return

            if path == "/api/sync":
                if sync_callback:
                    res = sync_callback()
                else:
                    recs, errs = inbox_imap.poll_all_imap_accounts()
                    imap_added = inbox_store.upsert_messages(recs)
                    res = {"ok": True, "imap_added": imap_added, "errors": errs}
                publish_update("manual_sync")
                self._send_json({**res, "counts": inbox_store.get_counts()})
                return

            if path == "/api/ingest/gmail":
                recs = body.get("messages") if isinstance(body.get("messages"), list) else []
                account = str(body.get("account") or "gmail")
                added = ingest_gmail_records(recs, account=account)
                self._send_json({"ok": True, "added": added, "counts": inbox_store.get_counts()})
                return

            if path.startswith("/api/media/lark/"):
                rest = path[len("/api/media/lark/") :].strip("/")
                parts = rest.split("/", 1)
                if len(parts) != 2:
                    self._send_json({"ok": False, "error": "invalid media path"}, 400)
                    return
                mid, fkey = urllib.parse.unquote(parts[0]), urllib.parse.unquote(parts[1])
                channel = (qs.get("channel") or [""])[0]
                img_bytes, mime, err = fetch_lark_image_bytes(mid, fkey, channel=channel)
                if not img_bytes:
                    self._send_json({"ok": False, "error": err or "not found"}, 404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(img_bytes)))
                self.send_header("Cache-Control", "private, max-age=86400")
                self.end_headers()
                self.wfile.write(img_bytes)
                return

            if path.startswith("/api/media/lark-b64/"):
                import base64

                rest = path[len("/api/media/lark-b64/") :].strip("/")
                parts = rest.split("/", 1)
                if len(parts) != 2:
                    self._send_json({"ok": False, "error": "invalid media path"}, 400)
                    return
                mid, fkey = urllib.parse.unquote(parts[0]), urllib.parse.unquote(parts[1])
                channel = (qs.get("channel") or [""])[0]
                img_bytes, mime, err = fetch_lark_image_bytes(mid, fkey, channel=channel)
                if not img_bytes:
                    self._send_json({"ok": False, "error": err or "not found"}, 404)
                    return
                b64 = base64.b64encode(img_bytes).decode("ascii")
                self._send_json({"ok": True, "mime": mime, "data_url": f"data:{mime};base64,{b64}"})
                return

            if path == "/api/avatars/batch":
                items = body.get("items") if isinstance(body.get("items"), list) else []
                clean_items = [
                    {"key": str(it.get("key") or ""), "name": str(it.get("name") or "")}
                    for it in items[:120]
                    if isinstance(it, dict) and it.get("key")
                ]
                avatars = inbox_avatars.resolve_avatars_batch(clean_items)
                self._send_json({"ok": True, "avatars": avatars})
                return

            if path == "/api/shortcuts":
                items = body.get("shortcuts") if isinstance(body.get("shortcuts"), list) else []
                saved = save_shortcuts(items)
                self._send_json({"ok": True, "shortcuts": saved})
                return

            if path == "/api/feedback":
                uid = str(body.get("uid") or "").strip()
                kind = str(body.get("kind") or "reply_quality").strip()
                expected = str(body.get("expected") or "").strip()
                if not uid or not expected:
                    self._send_json({"ok": False, "error": "请填写期望的助手处理方式"}, 400)
                    return
                msg = inbox_store.get_message_detail(uid) or {}
                fb = inbox_store.add_feedback(
                    message_uid=uid,
                    kind=kind,
                    expected=expected,
                    channel=str(msg.get("channel") or ""),
                    sender_name=str(msg.get("sender_name") or ""),
                    original_text=str(msg.get("content") or ""),
                    bot_reply_text=str(msg.get("bot_reply_text") or msg.get("watcher_note") or ""),
                    triage=str(msg.get("triage") or ""),
                )
                with contextlib.suppress(OSError):
                    append_eval_case_md(fb)
                publish_update("feedback_added")
                self._send_json({"ok": True, "feedback": fb, "open_count": len(inbox_store.list_feedback("open"))})
                return

            if path == "/api/feedback/resolve":
                fid = int(body.get("id") or 0)
                status = str(body.get("status") or "resolved")
                ok = inbox_store.resolve_feedback(fid, status=status)
                self._send_json({"ok": ok, "items": inbox_store.list_feedback("open")})
                return

            if path == "/api/watcher/config":
                if isinstance(body.get("rules"), dict):
                    WATCHER_RULES_PATH.parent.mkdir(parents=True, exist_ok=True)
                    tmp = WATCHER_RULES_PATH.with_suffix(f".tmp.{os.getpid()}")
                    tmp.write_text(json.dumps(body["rules"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    tmp.replace(WATCHER_RULES_PATH)
                if isinstance(body.get("persona"), str) and body["persona"].strip():
                    WATCHER_PERSONA_PATH.parent.mkdir(parents=True, exist_ok=True)
                    tmp_p = WATCHER_PERSONA_PATH.with_suffix(f".tmp.{os.getpid()}")
                    tmp_p.write_text(body["persona"].rstrip() + "\n", encoding="utf-8")
                    tmp_p.replace(WATCHER_PERSONA_PATH)
                self._send_json({"ok": True})
                return

            if path == "/api/launch-harness":
                target = str(body.get("target") or "claude")
                prompt = str(body.get("prompt") or "").strip()
                if not prompt:
                    self._send_json({"ok": False, "error": "缺少提示词内容"}, 400)
                    return
                res = launch_external_harness(target, prompt)
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            if path == "/api/mail-accounts":
                try:
                    saved = inbox_imap.save_account(body)
                    publish_update("mail_accounts_changed")
                    self._send_json({"ok": True, "account": saved, "accounts": inbox_imap.list_accounts_safe()})
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                return

            if path == "/api/mail-accounts/test":
                res = inbox_imap.test_account_connection(
                    account_id=str(body.get("id") or "") or None,
                    payload=body if body.get("imap_host") or body.get("email") or body.get("password") else None,
                )
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            if path == "/api/notify":
                # Internal ping from feishu_watcher or CLI after DB writes
                publish_update(str(body.get("reason") or "external_write"))
                self._send_json({"ok": True})
                return

            self._send_json({"ok": False, "error": "Not found"}, 404)

        def do_DELETE(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if not self._check_auth(parsed):
                self._send_json({"ok": False, "error": "unauthorized"}, 401)
                return
            if parsed.path.startswith("/api/mail-accounts/"):
                aid = urllib.parse.unquote(parsed.path[len("/api/mail-accounts/") :])
                ok = inbox_imap.delete_account(aid)
                if ok:
                    publish_update("mail_accounts_changed")
                self._send_json({"ok": ok, "accounts": inbox_imap.list_accounts_safe()})
                return
            self._send_json({"ok": False, "error": "Not found"}, 404)

    return InboxAPIHandler


def load_or_create_token() -> str:
    existing = _load_json_file(API_INFO_PATH, {})
    tok = str(existing.get("token") or "").strip() if isinstance(existing, dict) else ""
    if len(tok) >= 24:
        return tok
    return secrets.token_hex(24)


def write_api_info(port: int, token: str) -> None:
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(INBOX_DIR, 0o700)
    payload = {
        "host": "127.0.0.1",
        "port": port,
        "token": token,
        "pid": os.getpid(),
        "started_at": inbox_store.now_str(),
    }
    tmp = API_INFO_PATH.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(tmp, 0o600)
    tmp.replace(API_INFO_PATH)


def start_api_server(
    port: int = DEFAULT_PORT,
    sync_callback: Callable[[], dict[str, Any]] | None = None,
) -> tuple[ThreadingHTTPServer, threading.Thread, int, str]:
    inbox_store.init_db()
    token = load_or_create_token()
    handler_cls = make_handler(token=token, sync_callback=sync_callback)

    server: ThreadingHTTPServer | None = None
    for candidate_port in (port, 0):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", candidate_port), handler_cls)
            server.daemon_threads = True
            break
        except OSError:
            continue
    assert server is not None
    actual_port = int(server.server_address[1])
    write_api_info(actual_port, token)

    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True)
    thread.start()
    return server, thread, actual_port, token


def ping_running_api(reason: str = "external_write") -> None:
    """Best-effort notify running daemon API so SSE clients refresh immediately."""
    info = _load_json_file(API_INFO_PATH, {})
    if not isinstance(info, dict) or not info.get("port") or not info.get("token"):
        return
    import urllib.request

    url = f"http://127.0.0.1:{info['port']}/api/notify"
    data = json.dumps({"reason": reason}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "X-Inbox-Token": str(info["token"])},
        method="POST",
    )
    with contextlib.suppress(Exception):
        with urllib.request.urlopen(req, timeout=1.5):
            pass


if __name__ == "__main__":
    srv, _, actual_port, _ = start_api_server(int(os.environ.get("INBOX_API_PORT", DEFAULT_PORT)))
    print(f"[inbox-api] listening on http://127.0.0.1:{actual_port}", flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        srv.shutdown()
