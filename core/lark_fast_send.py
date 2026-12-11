#!/usr/bin/env python3
"""飞书极速发信与撤回脚本。

把收件人别名解析、任意路径附件切换目录发送、多附件+文字一次连发、
发出前检查语气、外部群半自动兜底（剪贴板+定位文件+唤起飞书窗口）与秒级撤回合并为单条命令。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

SCRIPT_PATH = Path(__file__).resolve()
CONTACTS_PATH = Path.home() / ".agent-inbox" / "contacts.json"
STATE_DIR = Path(os.environ.get("TMPDIR", "/tmp")) / "tiny-inbox"
LAST_SENT_PATH = STATE_DIR / "lark_last_sent.json"

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}

KAOMOJI_RE = re.compile(
    r"(\([≧≦´`^ω・°▽∀T_><;；=~～\-]{2,}\)|QwQ|QAQ|ฅ\^•ﻌ•\^ฅ|ヾ\([^)]+\)ﾉ)"
)
BANNED_TERMS = (
    "SHA256",
    "物理同构",
    "极速入场",
    "心智闭环",
    "组合拳",
    "抓手",
    "颗粒度",
    "赋能",
    "台账",
    "真相源",
    "闭环",
    "拉齐",
    "水位",
    "打穿",
    "击穿",
    "硬门禁",
    "护栏",
    "落盘",
    "收口",
    "销项",
)
CODE_FENCE_SPLIT_RE = re.compile(r"(```[\s\S]*?```)")


def cli_env() -> dict[str, str]:
    env = os.environ.copy()
    env["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"] = "1"
    env["LARKSUITE_CLI_NO_SKILLS_NOTIFIER"] = "1"
    return env


def emit(payload: dict[str, Any], exit_code: int = 0) -> int:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    sys.stdout.flush()
    return exit_code


def load_contacts() -> dict[str, Any]:
    if not CONTACTS_PATH.is_file():
        return {"default_target": "", "chats": {}, "users": {}}
    return json.loads(CONTACTS_PATH.read_text(encoding="utf-8"))


def save_contacts(data: dict[str, Any]) -> None:
    CONTACTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONTACTS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(CONTACTS_PATH)


def norm_key(text: str) -> str:
    return re.sub(r"\s+", "", text).strip().lower()


def run_lark_json(
    argv: list[str],
    cwd: Path | None = None,
    profile: str | None = None,
    stdin_text: str | None = None,
) -> tuple[int, dict[str, Any], str]:
    cmd = ["lark-cli"]
    if profile:
        cmd.extend(["--profile", profile])
    cmd.extend(argv)
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=cli_env(),
        input=stdin_text,
        capture_output=True,
        text=True,
        check=False,
    )
    raw = (proc.stdout or "").strip() or (proc.stderr or "").strip()
    parsed: dict[str, Any] = {}
    # lark-cli 在上传文件时可能先打印一行 "uploading file: xxx"，再输出 JSON 对象
    json_start = raw.find("{")
    if json_start >= 0:
        try:
            obj = json.loads(raw[json_start:])
            if isinstance(obj, dict):
                parsed = obj
        except json.JSONDecodeError:
            parsed = {}
    return proc.returncode, parsed, raw


def resolve_target(raw_target: str | None, contacts: dict[str, Any]) -> dict[str, Any]:
    target = (raw_target or "").strip() or str(contacts.get("default_target") or "")

    if target.startswith("oc_"):
        for name, info in contacts.get("chats", {}).items():
            if info.get("id") == target:
                return {
                    "kind": "chat",
                    "name": name,
                    "id": target,
                    "external": bool(info.get("external")),
                    "self_space": bool(info.get("self_space")),
                }
        return {"kind": "chat", "name": target, "id": target, "external": False, "self_space": False}

    if target.startswith("ou_"):
        for name, info in contacts.get("users", {}).items():
            if info.get("id") == target:
                return {
                    "kind": "user",
                    "name": name,
                    "id": target,
                    "external": False,
                    "self_space": bool(info.get("self_space")),
                }
        return {"kind": "user", "name": target, "id": target, "external": False, "self_space": False}

    key = norm_key(target)
    for bucket, kind in (("chats", "chat"), ("users", "user")):
        for name, info in contacts.get(bucket, {}).items():
            names = [name, *(info.get("aliases") or [])]
            if any(norm_key(n) == key for n in names):
                return {
                    "kind": kind,
                    "name": name,
                    "id": str(info["id"]),
                    "external": bool(info.get("external")),
                    "self_space": bool(info.get("self_space")),
                }

    # 本地未命中时自动搜索群聊与通讯录，唯一命中则自动写入缓存
    candidates: list[dict[str, Any]] = []
    rc_c, data_c, _ = run_lark_json(["im", "+chat-search", "--query", target, "--as", "user", "--format", "json"])
    if rc_c == 0 and data_c.get("ok"):
        for c in (data_c.get("data") or {}).get("chats") or []:
            if c.get("chat_id") and c.get("name"):
                candidates.append(
                    {
                        "kind": "chat",
                        "name": str(c["name"]),
                        "id": str(c["chat_id"]),
                        "external": bool(c.get("external")),
                        "self_space": False,
                    }
                )

    rc_u, data_u, _ = run_lark_json(["contact", "+search-user", "--query", target, "--as", "user", "--format", "json"])
    if rc_u == 0 and data_u.get("ok"):
        users_list = (data_u.get("data") or {}).get("users") or (data_u.get("data") or {}).get("items") or []
        for u in users_list:
            uid = u.get("open_id") or u.get("user_id")
            uname = u.get("name") or u.get("en_name")
            if uid and uname:
                candidates.append(
                    {
                        "kind": "user",
                        "name": str(uname),
                        "id": str(uid),
                        "external": False,
                        "self_space": False,
                    }
                )

    exact = [c for c in candidates if norm_key(c["name"]) == key]
    chosen_pool = exact if len(exact) == 1 else (candidates if len(candidates) == 1 else [])
    if len(chosen_pool) == 1:
        hit = chosen_pool[0]
        bucket = "chats" if hit["kind"] == "chat" else "users"
        entry: dict[str, Any] = {"id": hit["id"], "aliases": [target] if target != hit["name"] else []}
        if hit["kind"] == "chat":
            entry["external"] = hit["external"]
        contacts.setdefault(bucket, {})[hit["name"]] = entry
        save_contacts(contacts)
        return hit

    if len(candidates) > 1:
        raise ValueError(f"收件人「{target}」匹配到多个候选，请指定更准确的名称或 ID：{json.dumps(candidates, ensure_ascii=False)}")
    raise ValueError(f"未找到收件人或群聊「{target}」，请核对名称或传入 oc_xxx / ou_xxx。")


def clean_segment(segment: str, is_markdown: bool) -> str:
    # 去掉句中破折号，替换为中文逗号
    cleaned = re.sub(r"\s*——\s*", "，", segment)
    if not is_markdown:
        # 纯文本模式下剥除误写的 **加粗** 星号，避免飞书聊天气泡露出原始星号
        cleaned = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", cleaned)
    return cleaned


def sanitize_outbound_text(text: str, *, is_markdown: bool, skip_lint: bool) -> tuple[str, list[str]]:
    if skip_lint:
        return text, []

    parts = CODE_FENCE_SPLIT_RE.split(text)
    issues: list[str] = []
    out_parts: list[str] = []

    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            out_parts.append(part)
            continue
        if KAOMOJI_RE.search(part):
            issues.append(f"包含颜文字：{KAOMOJI_RE.search(part).group(0)}")
        for term in BANNED_TERMS:
            if term in part:
                issues.append(f"包含内部自测或包装词：{term}")
        out_parts.append(clean_segment(part, is_markdown))

    return "".join(out_parts).strip(), issues


def make_idem_key(prefix: str, seed: str, force_resend: bool) -> str:
    if force_resend:
        raw = f"{prefix}:{seed}:{uuid.uuid4().hex}"
    else:
        bucket = int(time.time() // 300)
        raw = f"{prefix}:{seed}:{bucket}"
    return f"fz-{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:28]}"


def copy_to_clipboard(text: str) -> bool:
    if not text:
        return False
    try:
        subprocess.run(["pbcopy"], input=text, text=True, check=True)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def open_manual_assist(
    resolved: dict[str, Any],
    text_body: str,
    media_files: list[Path],
    no_open: bool,
    reason: str,
) -> dict[str, Any]:
    copied = copy_to_clipboard(text_body) if text_body else False
    app_url = (
        f"feishu://client/chat/open?openChatId={resolved['id']}"
        if resolved["kind"] == "chat"
        else f"feishu://client/chat/open?openId={resolved['id']}"
    )
    opened_chat = False
    revealed_file: str | None = None

    if not no_open:
        if media_files:
            first = media_files[0]
            subprocess.run(["open", "-R", str(first)], check=False)
            revealed_file = str(first)
        subprocess.run(["open", app_url], check=False)
        opened_chat = True

    return {
        "ok": True,
        "mode": "manual_assist",
        "reason": reason,
        "recipient": {"name": resolved["name"], "id": resolved["id"], "kind": resolved["kind"]},
        "clipboard_copied": copied,
        "text": text_body,
        "files": [str(p) for p in media_files],
        "revealed_in_finder": revealed_file,
        "opened_feishu_url": app_url if opened_chat else None,
    }


def mark_chat_external(contacts: dict[str, Any], chat_id: str) -> None:
    changed = False
    for info in contacts.get("chats", {}).values():
        if info.get("id") == chat_id and not info.get("external"):
            info["external"] = True
            changed = True
    if changed:
        save_contacts(contacts)


def send_single_item(
    base_target_flags: list[str],
    identity: str,
    content_flags: list[str],
    idem_key: str,
    cwd: Path | None = None,
    is_reply: bool = False,
    profile: str | None = None,
    stdin_text: str | None = None,
) -> tuple[int, dict[str, Any], str]:
    subcmd = "+messages-reply" if is_reply else "+messages-send"
    argv = [
        "im",
        subcmd,
        "--as",
        identity,
        *base_target_flags,
        *content_flags,
        "--idempotency-key",
        idem_key,
        "--format",
        "json",
    ]
    return run_lark_json(argv, cwd=cwd, profile=profile, stdin_text=stdin_text)


def handle_recall(message_ids: list[str], identity: str, profile: str | None = None) -> int:
    results = []
    all_ok = True
    for mid in message_ids:
        rc, data, raw = run_lark_json(
            ["im", "messages", "delete", "--as", identity, "--message-id", mid, "--yes", "--format", "json"],
            profile=profile,
        )
        ok = rc == 0 and bool(data.get("ok", True))
        if not ok:
            all_ok = False
        results.append({"message_id": mid, "ok": ok, "response": data or raw})
    return emit({"ok": all_ok, "action": "recall", "results": results}, 0 if all_ok else 1)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="飞书极速发信与撤回工具")
    parser.add_argument("--to", "-t", help="收件人/群名称、别名、oc_xxx 或 ou_xxx（默认取 contacts.json 的 default_target）")
    parser.add_argument("--reply", help="回复指定 message_id (om_xxx)")
    parser.add_argument("--thread", action="store_true", help="与 --reply 配合，以话题形式回复")
    parser.add_argument("--text", "-m", help="发送纯文本消息")
    parser.add_argument("--text-file", help="从本地文件读取纯文本发送")
    parser.add_argument("--markdown", "--md", dest="markdown", help="发送轻量富文本 Markdown（转飞书 post）")
    parser.add_argument("--md-file", help="从本地文件读取 Markdown 正文发送")
    parser.add_argument("--file", "-f", action="append", default=[], help="发送本地文件（支持任意绝对路径，可重复传多个）")
    parser.add_argument("--image", "-i", action="append", default=[], help="发送本地图片（支持任意绝对路径，可重复传多个）")
    parser.add_argument(
        "--as",
        dest="identity",
        choices=["bot", "user", "assistant"],
        default="bot",
        help="发送身份：bot（默认，助手独立分身发声）/ user（明确要求时以主人本人身份发声）；assistant 为 bot 的兼容别名",
    )
    parser.add_argument("--profile", help="显式指定 lark-cli profile 名称（默认使用当前激活应用）")
    parser.add_argument("--raw", action="store_true", help="跳过发出前的语气检查与敏感词拦截，原样发送")
    parser.add_argument("--force-resend", action="store_true", help="5 分钟内同样内容默认不重发，加这个参数强制重发")
    parser.add_argument("--force-fallback", action="store_true", help="直接走本地剪贴板 + 打开飞书会话窗口模式")
    parser.add_argument("--no-open", action="store_true", help="触发外部群兜底时不自动弹开飞书和 Finder 窗口")
    parser.add_argument("--recall", nargs="+", metavar="OM_ID", help="立即撤回指定 message_id（支持多个）")
    parser.add_argument("--recall-last", action="store_true", help="立即撤回上一次通过本脚本发出的整组消息")
    parser.add_argument("--contacts", action="store_true", help="打印当前本地通讯录与别名表")
    parser.add_argument("positional", nargs="*", help="终端简写：[收件人] [文件或图片路径...] [说明文字]")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    contacts = load_contacts()

    profile: str | None = args.profile
    effective_identity = "bot" if args.identity == "assistant" else args.identity

    if args.contacts:
        return emit({"ok": True, "contacts_path": str(CONTACTS_PATH), "contacts": contacts})

    if args.recall:
        return handle_recall(args.recall, effective_identity, profile=profile)

    if args.recall_last:
        if not LAST_SENT_PATH.is_file():
            return emit({"ok": False, "error": "未找到最近一次发送记录"}, 1)
        last = json.loads(LAST_SENT_PATH.read_text(encoding="utf-8"))
        mids = [m for m in last.get("message_ids", []) if isinstance(m, str) and m.startswith("om_")]
        if not mids:
            return emit({"ok": False, "error": "最近一次记录中没有可撤回的 message_id", "last": last}, 1)
        return handle_recall(
            mids,
            str(last.get("identity") or effective_identity),
            profile=last.get("profile") or profile,
        )

    # 解析终端位置简写参数：fs <to> [files...] [text...]
    pos = list(args.positional)
    if pos and not args.to and not args.reply:
        args.to = pos.pop(0)

    extra_texts: list[str] = []
    for item in pos:
        candidate = Path(item).expanduser()
        if candidate.is_file():
            if candidate.suffix.lower() in IMAGE_EXTS:
                args.image.append(str(candidate))
            else:
                args.file.append(str(candidate))
        else:
            extra_texts.append(item)

    if extra_texts and not args.text and not args.markdown and not args.text_file and not args.md_file:
        args.text = "\n".join(extra_texts)

    if args.text_file:
        args.text = Path(args.text_file).expanduser().read_text(encoding="utf-8")
    if args.md_file:
        args.markdown = Path(args.md_file).expanduser().read_text(encoding="utf-8")

    if args.text and args.markdown:
        return emit({"ok": False, "error": "--text 与 --markdown 不能同时传入"}, 2)

    file_paths = [Path(p).expanduser().resolve() for p in args.file]
    image_paths = [Path(p).expanduser().resolve() for p in args.image]
    for p in [*file_paths, *image_paths]:
        if not p.is_file():
            return emit({"ok": False, "error": f"本地文件不存在：{p}"}, 2)

    has_text = bool((args.text and args.text.strip()) or (args.markdown and args.markdown.strip()))
    if not file_paths and not image_paths and not has_text:
        return emit({"ok": False, "error": "未提供要发送的文本、文件或图片"}, 2)

    is_reply = bool(args.reply)
    resolved: dict[str, Any] = {"kind": "reply", "name": args.reply, "id": args.reply, "external": False, "self_space": False}
    if not is_reply:
        try:
            resolved = resolve_target(args.to, contacts)
        except ValueError as exc:
            return emit({"ok": False, "error": str(exc)}, 2)

    is_markdown = bool(args.markdown and args.markdown.strip())
    raw_body = (args.markdown if is_markdown else args.text) or ""
    skip_lint = bool(args.raw or effective_identity == "bot" or resolved.get("self_space"))

    cleaned_body = ""
    if raw_body.strip():
        cleaned_body, lint_issues = sanitize_outbound_text(raw_body, is_markdown=is_markdown, skip_lint=skip_lint)
        if lint_issues:
            return emit(
                {
                    "ok": False,
                    "error": "代发口吻检查未通过，请改用平实本人日常口吻（若确需原样转发技术字段请加 --raw）",
                    "issues": lint_issues,
                },
                2,
            )

    all_media = [*image_paths, *file_paths]

    # 已知跨企业外部群且使用 user 身份时，0 秒直接进入本地半自动兜底
    if not is_reply and (args.force_fallback or (resolved.get("external") and effective_identity == "user")):
        reason = "force_fallback" if args.force_fallback else "external_chat_user_restricted"
        return emit(open_manual_assist(resolved, cleaned_body, all_media, args.no_open, reason), 0)

    if is_reply:
        target_flags = ["--message-id", str(args.reply)]
        if args.thread:
            target_flags.append("--reply-in-thread")
    elif resolved["kind"] == "chat":
        target_flags = ["--chat-id", resolved["id"]]
    else:
        target_flags = ["--user-id", resolved["id"]]

    sent_records: list[dict[str, Any]] = []

    # 1) 依次发送图片与文件（自动切换 cwd 到真实文件父目录，传 ./文件名 绕开绝对路径限制）
    media_jobs: list[tuple[str, Path]] = [*[("--image", p) for p in image_paths], *[("--file", p) for p in file_paths]]
    for flag, path in media_jobs:
        stat = path.stat()
        idem = make_idem_key(resolved["id"], f"{flag}:{path}:{stat.st_size}:{stat.st_mtime_ns}", args.force_resend)
        rc, data, raw = send_single_item(
            target_flags,
            effective_identity,
            [flag, f"./{path.name}"],
            idem,
            cwd=path.parent,
            is_reply=is_reply,
            profile=profile,
        )
        err_code = ((data.get("error") or {}).get("code")) if isinstance(data, dict) else None
        if rc != 0 or not data.get("ok"):
            if err_code == 230027 and not is_reply and effective_identity == "user":
                if resolved["kind"] == "chat":
                    mark_chat_external(contacts, resolved["id"])
                return emit(
                    open_manual_assist(resolved, cleaned_body, all_media, args.no_open, "feishu_error_230027"),
                    0,
                )
            return emit(
                {
                    "ok": False,
                    "step": f"send_{flag.lstrip('-')}",
                    "file": str(path),
                    "sent_so_far": sent_records,
                    "response": data or raw,
                },
                rc or 1,
            )
        msg_data = data.get("data") or {}
        sent_records.append(
            {
                "type": flag.lstrip("-"),
                "file": str(path),
                "message_id": msg_data.get("message_id"),
            }
        )

    # 2) 发送文本或 Markdown 说明
    if cleaned_body:
        content_flag = "--markdown" if is_markdown else "--text"
        idem = make_idem_key(resolved["id"], f"{content_flag}:{cleaned_body}", args.force_resend)
        # 通过 stdin 传正文，避免 lark-cli 将 @ 开头的消息当成 @file 读取或将 "-" 误判为 stdin 占位符
        rc, data, raw = send_single_item(
            target_flags,
            effective_identity,
            [content_flag, "-"],
            idem,
            is_reply=is_reply,
            profile=profile,
            stdin_text=cleaned_body,
        )
        err_code = ((data.get("error") or {}).get("code")) if isinstance(data, dict) else None
        if rc != 0 or not data.get("ok"):
            if err_code == 230027 and not is_reply and effective_identity == "user" and not sent_records:
                if resolved["kind"] == "chat":
                    mark_chat_external(contacts, resolved["id"])
                return emit(
                    open_manual_assist(resolved, cleaned_body, all_media, args.no_open, "feishu_error_230027"),
                    0,
                )
            return emit(
                {
                    "ok": False,
                    "step": "send_text",
                    "sent_so_far": sent_records,
                    "response": data or raw,
                },
                rc or 1,
            )
        msg_data = data.get("data") or {}
        sent_records.append(
            {
                "type": "markdown" if is_markdown else "text",
                "content": cleaned_body,
                "message_id": msg_data.get("message_id"),
            }
        )

    message_ids = [r["message_id"] for r in sent_records if r.get("message_id")]
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    summary_payload = {
        "ok": True,
        "mode": "api_sent",
        "identity": effective_identity,
        "profile": profile,
        "recipient": {"name": resolved["name"], "id": resolved["id"], "kind": resolved["kind"]},
        "message_ids": message_ids,
        "items": sent_records,
        "sent_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    LAST_SENT_PATH.write_text(json.dumps(summary_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return emit(summary_payload, 0)


if __name__ == "__main__":
    raise SystemExit(main())
