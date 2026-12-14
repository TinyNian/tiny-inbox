"""Feishu read-only queries. Search is a hint; only complete history advances a cursor."""
from __future__ import annotations

import json
import subprocess
from datetime import datetime
from zoneinfo import ZoneInfo


def timestamp(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, ZoneInfo("Asia/Shanghai")).isoformat()


class QuotaExceeded(Exception):
    pass


class LarkReader:
    def __init__(self, config: dict, env: dict):
        self.bin = config.get("bin") or "lark-cli"
        self.env = env
        self.page_size = str(min(50, max(1, int(config.get("page_size") or 50))))
        self.calls = 0

    def request(self, *args: str, body: dict | None = None) -> dict:
        self.calls += 1
        cmd = [self.bin, *args, "--as", "user", "--format", "json"]
        if body is not None:
            cmd.extend(["--data", "-"])
        try:
            proc = subprocess.run(cmd, env=self.env, capture_output=True, text=True,
                                  timeout=30, input=json.dumps(body) if body is not None else None)
            raw = proc.stdout.strip() or proc.stderr.strip()
            if proc.returncode and "99991403" in raw + proc.stderr:
                raise QuotaExceeded("99991403")
            reply = json.loads(raw)
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            raise RuntimeError(type(exc).__name__) from exc
        if not isinstance(reply, dict):
            raise RuntimeError("unexpected CLI response")
        if proc.returncode or reply.get("ok") is not True:
            detail = str(reply.get("error", {})) + proc.stderr
            if "99991403" in detail or "monthly api call quota" in detail.lower() or "month's api call quota" in detail.lower():
                raise QuotaExceeded("99991403")
            if "p2p chat not found" in detail.lower() and "--user-id" in args:
                return {"messages": [], "has_more": False}
            error = reply.get("error")
            code = error.get("code", "unknown") if isinstance(error, dict) else "unknown"
            raise RuntimeError(f"lark-cli failed (exit={proc.returncode}, code={code})")
        if not isinstance(reply.get("data"), dict):
            raise RuntimeError("missing response data")
        return reply["data"]

    def resolve_users(self, users: list[str], owner: str) -> dict[str, str]:
        result = {}
        for start in range(0, len(users), 50):
            batch = users[start:start + 50]
            data = self.request("api", "POST", "/open-apis/im/v1/chat_p2p/batch_query",
                                body={"chatter_ids": batch})
            chats = data.get("p2p_chats")
            if not isinstance(chats, list):
                raise RuntimeError("invalid P2P response")
            for chat in chats:
                if not isinstance(chat, dict):
                    raise RuntimeError("invalid P2P record")
                a, b = chat.get("chatter_id1"), chat.get("chatter_id2")
                user = b if a == owner else a if b == owner else None
                cid = chat.get("chat_id")
                if user in batch and isinstance(cid, str) and cid.startswith("oc_"):
                    result[user] = cid
        return result

    def changed(self, chats: dict[str, str], seen: dict, start: int, end: int) -> set[str]:
        active = set()
        ids = list(chats)
        for offset in range(0, len(ids), 40):
            batch = ids[offset:offset + 40]
            body = {"query": "", "filter": {"chat_ids": batch, "time_range": {
                "start_time": timestamp(start), "end_time": timestamp(end)}}}
            data = self.request("api", "POST", "/open-apis/im/v1/messages/search",
                                "--params", '{"page_size":50}', body=body)
            if not isinstance(data.get("items"), list) or not isinstance(data.get("has_more"), bool):
                raise RuntimeError("invalid search result")
            # Search is a bounded hint even on busy days. The hourly history pass
            # covers unindexed hits and chats beyond the first search page.
            for item in data["items"]:
                meta = item.get("meta_data") if isinstance(item, dict) else None
                if not isinstance(meta, dict) or not isinstance(item.get("id"), str):
                    raise RuntimeError("invalid search hit")
                cid = meta.get("chat_id")
                if cid in batch and item["id"] not in seen.get(chats[cid], []):
                    active.add(chats[cid])
        return active

    def history(self, target: list[str], start: int, end: int) -> list[dict]:
        args = ["im", "+chat-messages-list", *target, "--no-reactions", "--order", "asc",
                "--page-size", self.page_size, "--start", timestamp(start), "--end", timestamp(end)]
        messages = []
        tokens = set()
        page = []
        while True:
            data = self.request(*args, *page)
            rows = data.get("messages")
            if not isinstance(rows, list) or not isinstance(data.get("has_more"), bool):
                raise RuntimeError("incomplete history response")
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("message_id"), str) or not row["message_id"]:
                    raise RuntimeError("invalid message ID")
                if target[0] == "--chat-id" and row.get("chat_id") != target[1]:
                    raise RuntimeError("unexpected chat ID")
            messages.extend(rows)
            if not data["has_more"]:
                return messages
            token = data.get("page_token")
            if not isinstance(token, str) or not token or token in tokens:
                raise RuntimeError("invalid history cursor")
            tokens.add(token)
            page = ["--page-token", token]
