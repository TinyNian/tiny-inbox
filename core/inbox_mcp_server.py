#!/usr/bin/env python3
"""Platform-agnostic Stdio MCP Server for Tiny Inbox.

Allows Claude Code, Codex, Antigravity, or any MCP-compatible agent to query
unread messages, read message details, get local zero-token daily/weekly
digests, send replies, and mark messages read on demand without injecting
unread context into every turn via hooks.

Pure Python standard library (zero third-party dependencies).
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import inbox_digest  # noqa: E402
import inbox_store  # noqa: E402

API_INFO_PATH = Path.home() / ".agent-inbox" / "api.json"
SERVER_INFO = {"name": "tiny-inbox", "version": "2.0.0"}
PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "inbox_list",
        "description": "查询本地聚合收件箱消息（飞书群聊/私聊、助手值守回复、agent.qq.com 与 Gmail/IMAP 邮箱）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filter": {
                    "type": "string",
                    "enum": ["unread", "all", "replied", "tasks", "mail"],
                    "default": "unread",
                    "description": "筛选模式：unread(未读)、all(全部)、replied(助手已回)、tasks(待办)、mail(仅邮件)。",
                },
                "q": {
                    "type": "string",
                    "default": "",
                    "description": "按发件人、频道、主题或正文关键词搜索。",
                },
                "limit": {
                    "type": "integer",
                    "default": 20,
                    "minimum": 1,
                    "maximum": 80,
                    "description": "返回最大条数。",
                },
            },
        },
    },
    {
        "name": "inbox_detail",
        "description": "按消息 uid 获取完整正文、图片附件标识、助手值守处置记录以及已发送回复历史。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "uid": {"type": "string", "description": "消息唯一 uid（从 inbox_list 获取）。"},
            },
            "required": ["uid"],
        },
    },
    {
        "name": "inbox_digest",
        "description": "纯本地零模型费用生成今日日报或本周周报（汇总未读重点、助手值守处置与渠道分布）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "period": {
                    "type": "string",
                    "enum": ["today", "week"],
                    "default": "today",
                    "description": "汇总周期：today(今日日报) 或 week(本周周报)。",
                },
            },
        },
    },
    {
        "name": "inbox_reply",
        "description": "通过本地核心服务向指定消息的飞书会话或发件邮箱发送回复，并回写本地记录。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "uid": {"type": "string", "description": "要回复的消息 uid。"},
                "body": {"type": "string", "description": "回复正文内容。"},
                "identity": {
                    "type": "string",
                    "enum": ["user", "bot"],
                    "default": "user",
                    "description": "飞书回复身份：user(以 主人 本人发送) 或 bot(以助手机器人发送)；邮件忽略此项。",
                },
            },
            "required": ["uid", "body"],
        },
    },
    {
        "name": "inbox_ack",
        "description": "将指定消息或全部消息标记为已读或未读。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "uids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "要标记的消息 uid 列表。",
                },
                "all": {
                    "type": "boolean",
                    "default": False,
                    "description": "为 true 时将当前全部未读消息标为已读。",
                },
                "acked": {
                    "type": "boolean",
                    "default": True,
                    "description": "true 标为已读，false 标回未读。",
                },
            },
        },
    },
]


def _load_api_info() -> dict[str, Any] | None:
    if not API_INFO_PATH.is_file():
        return None
    try:
        data = json.loads(API_INFO_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("port") and data.get("token"):
            return data
    except (OSError, json.JSONDecodeError):
        return None
    return None


def _call_local_api(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[bool, Any]:
    info = _load_api_info()
    if not info:
        return False, "本地收件箱守护进程未启动（缺少 api.json）"
    url = f"http://127.0.0.1:{info['port']}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"X-Inbox-Token": str(info["token"])}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return True, json.loads(raw)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(err_body)
            return False, parsed.get("error") or err_body
        except json.JSONDecodeError:
            return False, err_body or f"HTTP {exc.code}"
    except Exception as exc:
        return False, str(exc)


def _handle_tool_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "inbox_list":
        fmode = str(args.get("filter") or "unread")
        q = str(args.get("q") or "")
        limit = max(1, min(80, int(args.get("limit") or 20)))
        qs = urllib.parse.urlencode({"filter": fmode, "q": q, "limit": limit})
        ok, data = _call_local_api("GET", f"/api/messages?{qs}")
        if not ok:
            inbox_store.init_db()
            data = inbox_store.query_messages(filter_mode=fmode, search=q, limit=limit)
        items = data.get("items") or []
        counts = data.get("counts") or {}
        lines = [
            f"收件箱（筛选：{fmode}，未读 {counts.get('unread', 0)} 条，返回 {len(items)} 条）",
            "",
        ]
        for it in items:
            flag = "已读" if it.get("acked") else "未读"
            snippet = " ".join(str(it.get("content") or "").split())[:120]
            subj = f" [{it.get('subject')}]" if it.get("subject") else ""
            lines.append(
                f"- `{it.get('uid')}` ({flag}) {it.get('sent_at', '')} | {it.get('channel', '')} | {it.get('sender_name', '')}{subj}: {snippet}"
            )
        return {"content": [{"type": "text", "text": "\n".join(lines)}]}

    if name == "inbox_detail":
        uid = str(args.get("uid") or "").strip()
        if not uid:
            return {"isError": True, "content": [{"type": "text", "text": "缺少参数 uid"}]}
        ok, data = _call_local_api("GET", f"/api/messages/{urllib.parse.quote(uid, safe='')}")
        msg = (data.get("message") if ok and isinstance(data, dict) else None)
        if msg is None:
            inbox_store.init_db()
            msg = inbox_store.get_message_detail(uid)
        if not msg:
            return {"isError": True, "content": [{"type": "text", "text": f"未找到消息：{uid}"}]}
        return {
            "content": [
                {"type": "text", "text": json.dumps(msg, ensure_ascii=False, indent=2)}
            ]
        }

    if name == "inbox_digest":
        period = str(args.get("period") or "today")
        ok, data = _call_local_api("GET", f"/api/digest?period={urllib.parse.quote(period)}")
        if not ok or not isinstance(data, dict):
            inbox_store.init_db()
            data = inbox_digest.build_digest(period=period)
        text = str(data.get("markdown") or json.dumps(data, ensure_ascii=False, indent=2))
        return {"content": [{"type": "text", "text": text}]}

    if name == "inbox_reply":
        uid = str(args.get("uid") or "").strip()
        body = str(args.get("body") or "").strip()
        identity = str(args.get("identity") or "user").strip()
        if not uid or not body:
            return {"isError": True, "content": [{"type": "text", "text": "uid 和 body 均为必填项"}]}
        ok, data = _call_local_api("POST", "/api/messages/reply", {"uid": uid, "body": body, "identity": identity})
        if not ok:
            return {"isError": True, "content": [{"type": "text", "text": f"发送失败：{data}"}]}
        return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}]}

    if name == "inbox_ack":
        payload = {
            "uids": args.get("uids") if isinstance(args.get("uids"), list) else [],
            "all": bool(args.get("all", False)),
            "acked": bool(args.get("acked", True)),
        }
        ok, data = _call_local_api("POST", "/api/messages/ack", payload)
        if not ok:
            inbox_store.init_db()
            changed = inbox_store.set_acked(uids=payload["uids"], ack_all=payload["all"], acked=payload["acked"])
            data = {"ok": True, "changed": changed, "counts": inbox_store.get_counts()}
        return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}]}

    return {"isError": True, "content": [{"type": "text", "text": f"未知工具：{name}"}]}


class StdioTransport:
    """Supports both newline-delimited JSON and Content-Length framed MCP stdio."""

    def __init__(self) -> None:
        self.use_content_length = False

    def read_message(self) -> dict[str, Any] | None:
        stdin = sys.stdin.buffer
        while True:
            line = stdin.readline()
            if not line:
                return None
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.lower().startswith(b"content-length:"):
                self.use_content_length = True
                length = int(stripped.split(b":", 1)[1].strip())
                while True:
                    hdr = stdin.readline()
                    if not hdr or hdr in (b"\r\n", b"\n"):
                        break
                body = stdin.read(length)
                if not body:
                    return None
                return json.loads(body.decode("utf-8"))
            return json.loads(stripped.decode("utf-8"))

    def write_message(self, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        stdout = sys.stdout.buffer
        if self.use_content_length:
            stdout.write(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii"))
            stdout.write(raw)
        else:
            stdout.write(raw + b"\n")
        stdout.flush()


def main() -> None:
    transport = StdioTransport()
    while True:
        try:
            msg = transport.read_message()
        except Exception:
            break
        if msg is None:
            break

        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        if method == "notifications/initialized" or req_id is None:
            continue

        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or PROTOCOL_VERSION)
            transport.write_message(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": client_proto,
                        "capabilities": {"tools": {}},
                        "serverInfo": SERVER_INFO,
                    },
                }
            )
            continue

        if method == "ping":
            transport.write_message({"jsonrpc": "2.0", "id": req_id, "result": {}})
            continue

        if method == "tools/list":
            transport.write_message({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
            continue

        if method == "tools/call":
            tname = str(params.get("name") or "")
            targs = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            try:
                res = _handle_tool_call(tname, targs)
            except Exception as exc:
                res = {"isError": True, "content": [{"type": "text", "text": f"执行异常：{exc}"}]}
            transport.write_message({"jsonrpc": "2.0", "id": req_id, "result": res})
            continue

        transport.write_message(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        )


if __name__ == "__main__":
    main()
