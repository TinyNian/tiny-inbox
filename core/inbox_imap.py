#!/usr/bin/env python3
"""Generic multi-account IMAP/SMTP connector for ~/.agent-inbox.

Works with Gmail, QQ Mail, 163 Mail, Exmail, Outlook, or any standard IMAP/SMTP
server using App Passwords / authorization codes stored securely under
~/.agent-inbox/mail_secrets.json (0600, outside Git).
"""

from __future__ import annotations

import contextlib
import email
import email.header
import email.utils
import html
import imaplib
import json
import os
import re
import smtplib
import ssl
import time
from datetime import datetime
from email.message import EmailMessage
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

TIMEZONE = ZoneInfo("Asia/Shanghai")
INBOX_DIR = Path.home() / ".agent-inbox"
ACCOUNTS_PATH = INBOX_DIR / "mail_accounts.json"
SECRETS_PATH = INBOX_DIR / "mail_secrets.json"
IMAP_STATE_PATH = INBOX_DIR / "imap_state.json"

PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "gmail": {
        "label": "Gmail",
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 465,
        "help": "需在 Google 账号安全页开启两步验证后生成 16 位应用专用密码。",
    },
    "qq": {
        "label": "QQ 邮箱",
        "imap_host": "imap.qq.com",
        "imap_port": 993,
        "smtp_host": "smtp.qq.com",
        "smtp_port": 465,
        "help": "在 QQ 邮箱「设置 → 账号」开启 IMAP/SMTP 服务并填入 16 位授权码。",
    },
    "163": {
        "label": "网易 163 邮箱",
        "imap_host": "imap.163.com",
        "imap_port": 993,
        "smtp_host": "smtp.163.com",
        "smtp_port": 465,
        "help": "在 163 邮箱「设置 → POP3/SMTP/IMAP」开启服务并填入授权密码。",
    },
    "exmail": {
        "label": "腾讯企业邮",
        "imap_host": "imap.exmail.qq.com",
        "imap_port": 993,
        "smtp_host": "smtp.exmail.qq.com",
        "smtp_port": 465,
        "help": "使用企业邮箱客户端专用密码登录。",
    },
    "outlook": {
        "label": "Outlook / Hotmail",
        "imap_host": "outlook.office365.com",
        "imap_port": 993,
        "smtp_host": "smtp.office365.com",
        "smtp_port": 587,
        "help": "使用应用密码或支持 IMAP 的账号凭据。",
    },
    "custom": {
        "label": "自定义 IMAP/SMTP",
        "imap_host": "",
        "imap_port": 993,
        "smtp_host": "",
        "smtp_port": 465,
        "help": "填写邮箱服务商提供的 IMAP 与 SMTP 主机和端口。",
    },
}

# 默认没有账号，在界面的「邮箱与工作流」里添加，或照 config/mail_accounts.example.json 写
DEFAULT_ACCOUNTS: list[dict[str, Any]] = []


class _HTMLText(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in {"script", "style", "head"}:
            self._skip += 1
        elif t in {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4"}:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in {"script", "style", "head"} and self._skip > 0:
            self._skip -= 1
        elif t in {"p", "div", "li", "tr"}:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = html.unescape("".join(self._parts))
        raw = re.sub(r"<!--[\s\S]*?-->", " ", raw)
        lines = [ln.strip() for ln in raw.splitlines()]
        out: list[str] = []
        blank = False
        for ln in lines:
            if not ln:
                if not blank and out:
                    out.append("")
                blank = True
            else:
                out.append(ln)
                blank = False
        return "\n".join(out).strip()


def _atomic_write_json(path: Path, data: Any) -> None:
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(INBOX_DIR, 0o700)
    tmp = path.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(tmp, 0o600)
    tmp.replace(path)


def _load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def load_accounts(ensure_default: bool = True) -> list[dict[str, Any]]:
    if not ACCOUNTS_PATH.is_file():
        if ensure_default:
            _atomic_write_json(ACCOUNTS_PATH, DEFAULT_ACCOUNTS)
        return json.loads(json.dumps(DEFAULT_ACCOUNTS))
    data = _load_json(ACCOUNTS_PATH, [])
    return data if isinstance(data, list) else []


def load_secrets() -> dict[str, str]:
    data = _load_json(SECRETS_PATH, {})
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def list_accounts_safe() -> list[dict[str, Any]]:
    accounts = load_accounts(ensure_default=True)
    secrets = load_secrets()
    state = _load_json(IMAP_STATE_PATH, {})
    result: list[dict[str, Any]] = []
    for acc in accounts:
        if not isinstance(acc, dict) or not acc.get("id"):
            continue
        aid = str(acc["id"])
        st = state.get(aid) if isinstance(state, dict) else {}
        item = dict(acc)
        item["has_password"] = bool(secrets.get(aid))
        item["last_sync_at"] = (st or {}).get("last_sync_at", "")
        item["last_error"] = (st or {}).get("last_error", "")
        result.append(item)
    return result


def save_account(payload: dict[str, Any]) -> dict[str, Any]:
    accounts = load_accounts(ensure_default=True)
    secrets = load_secrets()

    provider = str(payload.get("provider") or "custom").strip().lower()
    preset = PROVIDER_PRESETS.get(provider, PROVIDER_PRESETS["custom"])
    email_addr = str(payload.get("email") or "").strip()
    if not email_addr or "@" not in email_addr:
        raise ValueError("请填写合法的邮箱地址")

    raw_id = str(payload.get("id") or "").strip()
    if not raw_id:
        slug = re.sub(r"[^a-z0-9]+", "-", email_addr.lower()).strip("-")[:40]
        raw_id = f"{provider}-{slug}"

    record = {
        "id": raw_id,
        "label": str(payload.get("label") or preset["label"] or email_addr).strip(),
        "provider": provider,
        "email": email_addr,
        "username": str(payload.get("username") or email_addr).strip(),
        "imap_host": str(payload.get("imap_host") or preset["imap_host"]).strip(),
        "imap_port": int(payload.get("imap_port") or preset["imap_port"] or 993),
        "smtp_host": str(payload.get("smtp_host") or preset["smtp_host"]).strip(),
        "smtp_port": int(payload.get("smtp_port") or preset["smtp_port"] or 465),
        "folder": str(payload.get("folder") or "INBOX").strip() or "INBOX",
        "enabled": bool(payload.get("enabled", True)),
        "poll_interval_sec": max(30, int(payload.get("poll_interval_sec") or 60)),
    }

    if not record["imap_host"]:
        raise ValueError("请填写 IMAP 主机地址")

    password = str(payload.get("password") or "").strip()
    if password:
        # Strip spaces from Google 16-char app passwords like "abcd efgh ijkl mnop"
        if provider == "gmail":
            password = re.sub(r"\s+", "", password)
        secrets[raw_id] = password
        _atomic_write_json(SECRETS_PATH, secrets)

    updated = False
    for idx, acc in enumerate(accounts):
        if str(acc.get("id")) == raw_id:
            accounts[idx] = record
            updated = True
            break
    if not updated:
        accounts.append(record)
    _atomic_write_json(ACCOUNTS_PATH, accounts)

    out = dict(record)
    out["has_password"] = bool(secrets.get(raw_id))
    return out


def delete_account(account_id: str) -> bool:
    accounts = load_accounts(ensure_default=False)
    next_accounts = [a for a in accounts if str(a.get("id")) != account_id]
    if len(next_accounts) == len(accounts):
        return False
    _atomic_write_json(ACCOUNTS_PATH, next_accounts)
    secrets = load_secrets()
    if account_id in secrets:
        del secrets[account_id]
        _atomic_write_json(SECRETS_PATH, secrets)
    return True


def _decode_header(raw: str | None) -> str:
    if not raw:
        return ""
    parts = email.header.decode_header(raw)
    out: list[str] = []
    for chunk, charset in parts:
        if isinstance(chunk, bytes):
            enc = charset or "utf-8"
            try:
                out.append(chunk.decode(enc, errors="replace"))
            except LookupError:
                out.append(chunk.decode("utf-8", errors="replace"))
        else:
            out.append(str(chunk))
    return "".join(out).strip()


def _extract_body_and_attachments(msg: email.message.Message) -> tuple[str, list[str]]:
    text_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            ctype = (part.get_content_type() or "").lower()
            disp = (part.get("Content-Disposition") or "").lower()
            fname = part.get_filename()
            if fname or "attachment" in disp:
                attachments.append(_decode_header(fname) or "附件")
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                decoded = payload.decode(charset, errors="replace")
            except LookupError:
                decoded = payload.decode("utf-8", errors="replace")
            if ctype == "text/plain":
                text_parts.append(decoded.strip())
            elif ctype == "text/html":
                html_parts.append(decoded)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            try:
                decoded = payload.decode(charset, errors="replace")
            except LookupError:
                decoded = payload.decode("utf-8", errors="replace")
            if (msg.get_content_type() or "").lower() == "text/html":
                html_parts.append(decoded)
            else:
                text_parts.append(decoded.strip())

    body = "\n\n".join(p for p in text_parts if p).strip()
    if not body and html_parts:
        parser = _HTMLText()
        with contextlib.suppress(Exception):
            parser.feed(html_parts[0])
            parser.close()
        body = parser.get_text()
    if not body:
        body = "(无正文内容)"
    return body[:16000], attachments[:10]


def test_account_connection(account_id: str | None = None, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    acc: dict[str, Any] | None = None
    password = ""
    if payload:
        provider = str(payload.get("provider") or "custom").strip().lower()
        preset = PROVIDER_PRESETS.get(provider, PROVIDER_PRESETS["custom"])
        acc = {
            "id": str(payload.get("id") or ""),
            "email": str(payload.get("email") or "").strip(),
            "username": str(payload.get("username") or payload.get("email") or "").strip(),
            "imap_host": str(payload.get("imap_host") or preset["imap_host"]).strip(),
            "imap_port": int(payload.get("imap_port") or preset["imap_port"] or 993),
            "folder": str(payload.get("folder") or "INBOX").strip() or "INBOX",
        }
        password = str(payload.get("password") or "").strip()
        if provider == "gmail":
            password = re.sub(r"\s+", "", password)
        if not password and acc["id"]:
            password = load_secrets().get(acc["id"], "")
    elif account_id:
        for item in load_accounts(ensure_default=True):
            if str(item.get("id")) == account_id:
                acc = item
                break
        password = load_secrets().get(account_id, "")

    if not acc or not acc.get("imap_host") or not acc.get("username"):
        return {"ok": False, "error": "缺少 IMAP 主机或账号配置"}
    if not password:
        return {"ok": False, "error": "尚未填写应用专用密码 / 授权码"}

    try:
        ctx = ssl.create_default_context()
        with imaplib.IMAP4_SSL(acc["imap_host"], int(acc["imap_port"]), ssl_context=ctx, timeout=15) as client:
            client.login(acc["username"], password)
            status, data = client.select(acc.get("folder") or "INBOX", readonly=True)
            if status != "OK":
                return {"ok": False, "error": f"无法打开文件夹 {acc.get('folder') or 'INBOX'}"}
            total = int((data[0] or b"0").decode("utf-8", errors="ignore") or 0)
            client.logout()
            return {"ok": True, "message": f"连接成功，收件箱共有 {total} 封邮件"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def poll_imap_account(acc: dict[str, Any], password: str, max_fetch: int = 12) -> tuple[list[dict[str, Any]], str]:
    aid = str(acc["id"])
    state = _load_json(IMAP_STATE_PATH, {})
    if not isinstance(state, dict):
        state = {}
    acc_state = state.get(aid) if isinstance(state.get(aid), dict) else {}
    last_uid = int(acc_state.get("last_uid") or 0)

    records: list[dict[str, Any]] = []
    err_msg = ""
    try:
        ctx = ssl.create_default_context()
        with imaplib.IMAP4_SSL(acc["imap_host"], int(acc["imap_port"]), ssl_context=ctx, timeout=20) as client:
            client.login(acc["username"], password)
            status, _ = client.select(acc.get("folder") or "INBOX", readonly=True)
            if status != "OK":
                raise RuntimeError(f"无法打开文件夹 {acc.get('folder') or 'INBOX'}")

            if last_uid > 0:
                typ, data = client.uid("search", None, f"UID {last_uid + 1}:*")
            else:
                typ, data = client.uid("search", None, "ALL")

            raw_uids = (data[0] or b"").decode("ascii", errors="ignore").split() if typ == "OK" and data else []
            uid_ints = sorted({int(u) for u in raw_uids if u.isdigit() and int(u) > last_uid})
            target_uids = uid_ints[-max_fetch:] if last_uid == 0 else uid_ints[:max_fetch]

            new_max_uid = last_uid
            for mail_uid in target_uids:
                ftyp, fdata = client.uid("fetch", str(mail_uid), "(RFC822)")
                if ftyp != "OK" or not fdata:
                    continue
                raw_bytes = b""
                for part in fdata:
                    if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], bytes):
                        raw_bytes = part[1]
                        break
                if not raw_bytes:
                    continue
                msg = email.message_from_bytes(raw_bytes)
                subject = _decode_header(msg.get("Subject")) or "(无主题)"
                raw_from = _decode_header(msg.get("From"))
                display_name, sender_email = email.utils.parseaddr(raw_from)
                sender_name = display_name or sender_email or raw_from or "未知发件人"
                rfc_msg_id = (msg.get("Message-ID") or "").strip()

                sent_dt: datetime | None = None
                raw_date = msg.get("Date")
                if raw_date:
                    with contextlib.suppress(Exception):
                        parsed_dt = email.utils.parsedate_to_datetime(raw_date)
                        if parsed_dt is not None:
                            sent_dt = parsed_dt.astimezone(TIMEZONE) if parsed_dt.tzinfo else parsed_dt.replace(tzinfo=TIMEZONE)
                sent_at = (sent_dt or datetime.now(TIMEZONE)).strftime("%Y-%m-%d %H:%M")
                recv_ts = sent_dt.timestamp() if sent_dt else time.time()

                body, attachments = _extract_body_and_attachments(msg)
                label = str(acc.get("label") or acc.get("provider") or "邮箱")
                records.append(
                    {
                        "uid": f"imap:{aid}:{mail_uid}",
                        "source": "imap_mail",
                        "account": str(acc.get("email") or aid),
                        "channel": f"{label} · {acc.get('email')}",
                        "chat_id": aid,
                        "message_id": rfc_msg_id or str(mail_uid),
                        "sender_name": sender_name,
                        "sender_id": sender_email or sender_name,
                        "sender_email": sender_email,
                        "subject": subject,
                        "content": body,
                        "msg_type": "email",
                        "attachments": attachments,
                        "link": "",
                        "sent_at": sent_at,
                        "received_ts": recv_ts,
                        "acked": False,
                        "via": "imap",
                    }
                )
                if mail_uid > new_max_uid:
                    new_max_uid = mail_uid

            client.logout()
            acc_state["last_uid"] = new_max_uid
            acc_state["last_sync_at"] = datetime.now(TIMEZONE).strftime("%Y-%m-%d %H:%M:%S")
            acc_state["last_error"] = ""
    except Exception as exc:
        err_msg = str(exc)
        acc_state["last_sync_at"] = datetime.now(TIMEZONE).strftime("%Y-%m-%d %H:%M:%S")
        acc_state["last_error"] = err_msg[:240]

    state[aid] = acc_state
    _atomic_write_json(IMAP_STATE_PATH, state)
    return records, err_msg


def poll_all_imap_accounts() -> tuple[list[dict[str, Any]], list[str]]:
    accounts = load_accounts(ensure_default=True)
    secrets = load_secrets()
    all_records: list[dict[str, Any]] = []
    errors: list[str] = []
    for acc in accounts:
        if not acc.get("enabled"):
            continue
        aid = str(acc.get("id") or "")
        pw = secrets.get(aid, "")
        if not pw:
            continue
        recs, err = poll_imap_account(acc, pw)
        all_records.extend(recs)
        if err:
            errors.append(f"{acc.get('email')}: {err}")
    return all_records, errors


def send_smtp_reply(
    account_id: str,
    to_email: str,
    subject: str,
    body: str,
    in_reply_to: str = "",
) -> dict[str, Any]:
    acc = next((a for a in load_accounts(ensure_default=False) if str(a.get("id")) == account_id), None)
    if not acc:
        return {"ok": False, "error": f"找不到邮箱账号配置: {account_id}"}
    password = load_secrets().get(account_id, "")
    if not password:
        return {"ok": False, "error": "该邮箱尚未配置应用专用密码"}
    if not to_email or "@" not in to_email:
        return {"ok": False, "error": "原邮件缺少有效发件人邮箱地址"}

    msg = EmailMessage()
    msg["From"] = acc["email"]
    msg["To"] = to_email
    reply_subject = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    msg["Subject"] = reply_subject
    if in_reply_to and "@" in in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body)

    host = str(acc.get("smtp_host") or "").strip()
    port = int(acc.get("smtp_port") or 465)
    if not host:
        return {"ok": False, "error": "该邮箱未配置 SMTP 主机"}

    try:
        ctx = ssl.create_default_context()
        if port == 587:
            with smtplib.SMTP(host, port, timeout=20) as smtp:
                smtp.starttls(context=ctx)
                smtp.login(acc["username"], password)
                smtp.send_message(msg)
        else:
            with smtplib.SMTP_SSL(host, port, context=ctx, timeout=20) as smtp:
                smtp.login(acc["username"], password)
                smtp.send_message(msg)
        return {"ok": True, "to": to_email, "subject": reply_subject}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
