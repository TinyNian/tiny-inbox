#!/usr/bin/env python3
"""Local avatar resolver and disk cache for Tiny Inbox.

Resolves real avatars with zero external client requests (returns cached local
bytes / data URLs so Antigravity strict CSP never blocks images):
1. Feishu group chats (`oc_...`): via `lark-cli api GET /open-apis/im/v1/chats/<chat_id> --as user`
2. Feishu users (`ou_...`): via `lark-cli api GET /open-apis/contact/v3/users/batch --as user`
   (falls back to local team portraits under `~/.agent-inbox/portraits/` if missing)
3. Feishu bots (`cli_...`, e.g., 助手): via `lark-cli api GET /open-apis/bot/v3/info --as bot`
4. External emails: sender domain favicon (cached locally), or None for crisp monogram fallback.

Cached under `~/.agent-inbox/avatars/` with 7-day TTL and resized thumbnails
(<= 96px) so batch data-URL payloads remain small and instant.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

INBOX_DIR = Path.home() / ".agent-inbox"
AVATAR_DIR = INBOX_DIR / "avatars"
META_PATH = AVATAR_DIR / "index.json"
LOCAL_PORTRAIT_DIR = INBOX_DIR / "portraits"

TTL_SECONDS = 7 * 86400
NEGATIVE_TTL_SECONDS = 12 * 3600
_LOCK = threading.Lock()

# 本地头像：把图片放进 ~/.agent-inbox/portraits/，文件名用发件人的名字（如 张三.jpg），优先于飞书头像
_LOCAL_NAME_MAP: dict[str, str] = {}


def _exec_env() -> dict[str, str]:
    env = os.environ.copy()
    extra = ["/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local" / "bin")]
    cur = env.get("PATH", "")
    parts = [p for p in extra if p not in cur.split(":")]
    if parts:
        env["PATH"] = ":".join(parts) + (":" + cur if cur else "")
    return env


def _ensure_dir() -> None:
    AVATAR_DIR.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(AVATAR_DIR, 0o700)


def _load_meta() -> dict[str, Any]:
    if not META_PATH.is_file():
        return {}
    try:
        data = json.loads(META_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_meta(meta: dict[str, Any]) -> None:
    _ensure_dir()
    tmp = META_PATH.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(tmp, 0o600)
    tmp.replace(META_PATH)


def _run_lark_json(args: list[str], timeout: int = 12) -> dict[str, Any]:
    proc = subprocess.run(
        ["lark-cli", *args],
        env=_exec_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    raw = (proc.stdout or "").strip()
    start = raw.find("{")
    if start < 0:
        return {}
    try:
        return json.loads(raw[start:])
    except json.JSONDecodeError:
        return {}


def _shrink_image_bytes(raw: bytes, ext_hint: str = ".jpg") -> tuple[bytes, str]:
    """Shrink large portrait images to <= 96px JPEG/PNG using macOS sips."""
    if len(raw) <= 28_000:
        mime = "image/png" if raw[:8] == b"\x89PNG\r\n\x1a\n" else (
            "image/webp" if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP" else "image/jpeg"
        )
        return raw, mime

    tmp_in = Path(f"/tmp/ti_av_in_{os.getpid()}_{time.time_ns()}{ext_hint}")
    tmp_out = Path(f"/tmp/ti_av_out_{os.getpid()}_{time.time_ns()}.jpg")
    try:
        tmp_in.write_bytes(raw)
        proc = subprocess.run(
            ["sips", "-Z", "96", "-s", "format", "jpeg", "-s", "formatOptions", "82", str(tmp_in), "--out", str(tmp_out)],
            capture_output=True,
            timeout=8,
            check=False,
        )
        if proc.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 0:
            return tmp_out.read_bytes(), "image/jpeg"
    except Exception:
        pass
    finally:
        with contextlib.suppress(OSError):
            tmp_in.unlink()
        with contextlib.suppress(OSError):
            tmp_out.unlink()

    mime = "image/png" if raw[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
    return raw, mime


def _download_url(url: str, timeout: int = 8) -> tuple[bytes | None, str]:
    if not url or not re.match(r"^https?://", url):
        return None, ""
    try:
        proc = subprocess.run(
            ["curl", "-fsSL", "--max-time", str(timeout), "--max-filesize", str(2 * 1024 * 1024), "-A", "Mozilla/5.0", url],
            capture_output=True,
            timeout=timeout + 2,
            check=False,
        )
        data = proc.stdout or b""
        if proc.returncode != 0 or len(data) < 64:
            return None, ""
        # Verify image magic bytes (PNG / JPEG / GIF / WEBP / ICO)
        is_png = data[:8] == b"\x89PNG\r\n\x1a\n"
        is_jpg = data[:2] == b"\xff\xd8"
        is_gif = data[:6] in (b"GIF87a", b"GIF89a")
        is_webp = data[:4] == b"RIFF" and data[8:12] == b"WEBP"
        is_ico = data[:4] == b"\x00\x00\x01\x00"
        if not (is_png or is_jpg or is_gif or is_webp or is_ico):
            return None, ""
        ext_hint = ".png" if is_png else (".webp" if is_webp else (".ico" if is_ico else ".jpg"))
        if is_ico:
            # Convert ICO to PNG via sips for universal data URL support
            return _shrink_image_bytes(data + b"\x00" * 30000, ".ico")
        return _shrink_image_bytes(data, ext_hint)
    except Exception:
        return None, ""


def _store_cached_file(key: str, data: bytes, mime: str) -> str:
    _ensure_dir()
    ext = ".png" if "png" in mime else (".webp" if "webp" in mime else ".jpg")
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:20]
    fname = f"{digest}{ext}"
    fpath = AVATAR_DIR / fname
    tmp = fpath.with_suffix(ext + f".tmp.{os.getpid()}")
    tmp.write_bytes(data)
    with contextlib.suppress(OSError):
        os.chmod(tmp, 0o600)
    tmp.replace(fpath)
    return fname


def _read_cached_data_url(entry: dict[str, Any]) -> str | None:
    fname = entry.get("file")
    mime = entry.get("mime") or "image/jpeg"
    if not fname:
        return None
    fpath = AVATAR_DIR / fname
    if not fpath.is_file():
        return None
    try:
        b64 = base64.b64encode(fpath.read_bytes()).decode("ascii")
        return f"data:{mime};base64,{b64}"
    except OSError:
        return None


def _local_portrait_for_name(name: str) -> Path | None:
    if not name or not LOCAL_PORTRAIT_DIR.is_dir():
        return None
    norm = name.strip().lower()
    mapped = _LOCAL_NAME_MAP.get(norm) or _LOCAL_NAME_MAP.get(name.strip())
    candidates = [mapped] if mapped else [name.strip()]
    for prefix in candidates:
        for ext in (".jpg", ".jpeg", ".png", ".webp"):
            p = LOCAL_PORTRAIT_DIR / f"{prefix}_原图{ext}"
            if p.is_file():
                return p
            p2 = LOCAL_PORTRAIT_DIR / f"{prefix}{ext}"
            if p2.is_file():
                return p2
    return None


def _resolve_feishu_users_batch(open_ids: list[str]) -> dict[str, str]:
    """Fetch Feishu user avatar URLs in batch via contact/v3/users/batch."""
    clean = [uid for uid in dict.fromkeys(open_ids) if re.match(r"^ou_[A-Za-z0-9]+$", uid)]
    if not clean:
        return {}
    out: dict[str, str] = {}
    for i in range(0, len(clean), 50):
        chunk = clean[i : i + 50]
        res = _run_lark_json(
            [
                "api",
                "GET",
                "/open-apis/contact/v3/users/batch",
                "--as",
                "user",
                "--params",
                json.dumps({"user_ids": chunk, "user_id_type": "open_id"}),
            ]
        )
        items = ((res.get("data") or {}).get("items")) or []
        for it in items:
            oid = str(it.get("open_id") or "")
            av = it.get("avatar") if isinstance(it.get("avatar"), dict) else {}
            url = str(av.get("avatar_240") or av.get("avatar_72") or av.get("avatar_origin") or "").strip()
            if oid and url:
                out[oid] = url
    return out


def _resolve_feishu_chat_avatar(chat_id: str) -> str:
    if not re.match(r"^oc_[A-Za-z0-9]+$", chat_id):
        return ""
    res = _run_lark_json(["api", "GET", f"/open-apis/im/v1/chats/{chat_id}", "--as", "user"])
    return str(((res.get("data") or {}).get("avatar")) or "").strip()


def _resolve_assistant_bot_avatar() -> str:
    res = _run_lark_json(["api", "GET", "/open-apis/bot/v3/info", "--as", "bot"])
    return str(((res.get("data") or {}).get("avatar_url")) or "").strip()


def _resolve_email_favicon(email_addr: str) -> tuple[bytes | None, str]:
    if "@" not in email_addr:
        return None, ""
    domain = email_addr.rsplit("@", 1)[1].strip().lower()
    if not domain or "." not in domain:
        return None, ""
    # Skip generic personal mail domains (no meaningful sender logo)
    if domain in {"gmail.com", "qq.com", "163.com", "126.com", "outlook.com", "hotmail.com", "icloud.com", "foxmail.com"}:
        return None, ""
    # Use root registrable-ish domain for subdomains like accounts.google.com -> google.com
    parts = domain.split(".")
    root_domain = ".".join(parts[-2:]) if len(parts) >= 2 else domain
    urls = [
        f"https://www.google.com/s2/favicons?domain={urllib.parse.quote(root_domain)}&sz=64",
        f"https://{root_domain}/favicon.ico",
    ]
    for u in urls:
        data, mime = _download_url(u, timeout=4)
        if data:
            return data, mime
    return None, ""


def resolve_avatars_batch(requests: list[dict[str, str]]) -> dict[str, str]:
    """Resolve a batch of avatar keys into cached data URLs.

    Each request item: {"key": "user:ou_xxx" | "chat:oc_xxx" | "bot:cli_xxx" | "mail:a@b.com", "name": "optional"}
    Returns {key: data_url} for resolved entries.
    """
    now = time.time()
    result: dict[str, str] = {}
    missing: list[dict[str, str]] = []

    with _LOCK:
        meta = _load_meta()
        for item in requests:
            key = str(item.get("key") or "").strip()
            if not key or key in result:
                continue
            ent = meta.get(key)
            if isinstance(ent, dict):
                ts = float(ent.get("ts") or 0)
                if ent.get("miss"):
                    if now - ts < NEGATIVE_TTL_SECONDS:
                        continue
                elif now - ts < TTL_SECONDS:
                    durl = _read_cached_data_url(ent)
                    if durl:
                        result[key] = durl
                        continue
            missing.append({"key": key, "name": str(item.get("name") or "").strip()})

    if not missing:
        return result

    # 1. Batch fetch Feishu users first
    user_ids = [m["key"][5:] for m in missing if m["key"].startswith("user:ou_")]
    feishu_user_urls = _resolve_feishu_users_batch(user_ids) if user_ids else {}

    # 2. Fetch bot info once if needed
    bot_avatar_url = ""
    if any(m["key"].startswith("bot:") for m in missing):
        bot_avatar_url = _resolve_assistant_bot_avatar()

    updates: dict[str, Any] = {}
    for m in missing:
        key = m["key"]
        name = m["name"]
        data: bytes | None = None
        mime = ""

        if key.startswith("user:"):
            oid = key[5:]
            url = feishu_user_urls.get(oid) or ""
            if url:
                data, mime = _download_url(url)
            if not data and name:
                p = _local_portrait_for_name(name)
                if p:
                    data, mime = _shrink_image_bytes(p.read_bytes(), p.suffix.lower())
        elif key.startswith("chat:"):
            cid = key[5:]
            url = _resolve_feishu_chat_avatar(cid)
            if url:
                data, mime = _download_url(url)
        elif key.startswith("bot:"):
            if key.startswith("bot:") and bot_avatar_url:
                data, mime = _download_url(bot_avatar_url)
        elif key.startswith("mail:"):
            addr = key[5:]
            data, mime = _resolve_email_favicon(addr)

        if data:
            fname = _store_cached_file(key, data, mime or "image/jpeg")
            ent = {"file": fname, "mime": mime or "image/jpeg", "ts": now}
            updates[key] = ent
            durl = _read_cached_data_url(ent)
            if durl:
                result[key] = durl
        else:
            updates[key] = {"miss": True, "ts": now}

    if updates:
        with _LOCK:
            meta = _load_meta()
            meta.update(updates)
            _save_meta(meta)

    return result


def get_avatar_bytes(key: str, name: str = "") -> tuple[bytes | None, str]:
    """Return raw bytes + mime for a single avatar key (for HTTP GET /api/avatar)."""
    resolve_avatars_batch([{"key": key, "name": name}])
    meta = _load_meta()
    ent = meta.get(key)
    if not isinstance(ent, dict) or not ent.get("file"):
        return None, ""
    fpath = AVATAR_DIR / str(ent["file"])
    if not fpath.is_file():
        return None, ""
    return fpath.read_bytes(), str(ent.get("mime") or "image/jpeg")
