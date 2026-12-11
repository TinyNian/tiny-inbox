#!/usr/bin/env python3
"""助手飞书常驻值守触发器（复用单一常驻 Antigravity session）。

由 agent_inbox.py（实时长连接 + 12s 轮询）或每小时兜底 Automation 触发：
1. 读取 ~/.agent-inbox/inbox.jsonl 中未值守处理的飞书消息；
2. 用代码级硬规则执行渠道分级与防机器人互聊死循环；
3. 唤醒并复用同一个常驻 Antigravity session（"助手飞书值守"）做出 JSON 决策；
4. 由确定性 Python 层执行：发送助手回复（仅允许白名单且非机器人来源）、
   将任务去重追加到待办清单文件、私聊汇总给主人，并更新收件箱分流状态。
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import inbox_api
import inbox_profile
import inbox_store
import inbox_threads

TIMEZONE = ZoneInfo("Asia/Shanghai")
PROFILE = inbox_profile.profile()
VAULT_ROOT = inbox_profile.workspace_root()
STAGING_TODO_PATH = inbox_profile.todo_file()
FAST_SEND_SCRIPT = inbox_profile.CORE_DIR / "lark_fast_send.py"
INBOX_SCRIPT = inbox_profile.CORE_DIR / "agent_inbox.py"
RULES_CONFIG_PATH = inbox_profile.RULES_PATH
DEFAULT_PERSONA_PATH = inbox_profile.PERSONA_PATH

INBOX_DIR = Path.home() / ".agent-inbox"
INBOX_PATH = INBOX_DIR / "inbox.jsonl"
INBOX_LOCK_PATH = INBOX_DIR / ".lock"
WATCHER_LOCK_PATH = INBOX_DIR / "watcher.lock"
WATCHER_STATE_PATH = INBOX_DIR / "watcher_state.json"
WATCHER_LOG_PATH = INBOX_DIR / "watcher.log"

AGY_BIN = shutil.which("agy") or str(Path.home() / ".local/bin/agy")
DEFAULT_MODEL = ""  # 空着就用 agy 自己的默认模型，要指定写进 rules.json 的 runner.model
MAX_TURNS_PER_SESSION = 60

# 身份和群白名单都来自 ~/.agent-inbox/rules.json，代码里不带任何默认 ID
OWNER_OPEN_ID = ""
SELF_BOT_IDS: set[str] = set()
SELF_BOT_NAMES = {PROFILE["assistant_name"]}
AUTO_REPLY_CHAT_IDS: set[str] = set()
TASK_ONLY_CHAT_IDS: set[str] = set()
# 常见的系统机器人名称（防机器人之间互相回复陷入死循环），自己团队的机器人写进 rules.json 的 known_other_bot_names
KNOWN_OTHER_BOT_NAMES = {"多维表格助手", "开发者小助手", "审批", "飞书助手", "管理员小助手"}

# 协议文本只在常驻会话的第 1 轮发给模型。改了协议就改这个版本号，下一批消息会自动换一个新会话
PROTOCOL_VERSION = "2026-12-10-chat-context"

WATCHER_JSON_PROTOCOL = """### 渠道与行为分级（必须严格遵守）
1. `mode == "group_auto_reply"`（白名单可回复群）或 `mode == "dm_to_bot"`（同事私聊助手）：
   - 如果 `is_bot_sender == true` 且 `bot_may_reply == false`：**绝对禁止回复**（`action` 只能是 `"task"` 或 `"ignore"`），防止机器人互相回复刷屏。
   - 如果 `is_bot_sender == true` 且 `bot_may_reply == true`：对方机器人明确 @ 了你，可以接话（`"reply"`），按人格写，简短，一次只回一条；觉得没必要接就 `"ignore"`。系统会限制连续接话的轮数，到上限后 `bot_may_reply` 会变成 false。
   - 如果是日常闲聊、打招呼、开玩笑、或者明确 `@助手` 找你聊天：判断值不值得回；值得回就选 `"reply"`（若同时含任务选 `"reply_and_task"`），按上方助手飞书人格写 `reply_text`；如果是大家正常互聊不需要助手插嘴，就选 `"ignore"`。
   - 如果是派活、需求确认、收集资料、需要主人拍板或处理的正事：选 `"task"`（不要替主人乱承诺；若是 `@助手` 找你转达给主人，可以选 `"reply_and_task"`，在 `reply_text` 里简短回一句「收到，我先帮你记下来转给主人」）。
2. `mode == "group_task_only"`（只记待办群）：
   - **绝对禁止回复**（`action` 只能是 `"task"` 或 `"ignore"`）。只看有没有需要主人跟进的任务/决策；有就提炼简洁清晰的 `task_summary`，没有就 `"ignore"`。
3. `mode == "group_owner_call"`（主人自己在群里点名叫你，或者紧接着你的话继续往下说）：
   - 这是主人给你的话，照他说的做：让你说什么、接谁的话、陪谁聊，就在 `reply_text` 里说（`"reply"`）。不要把它记成待办（不用 `"task"`、`"maybe"`）。他只是提到你、并不需要你出声时选 `"ignore"`。
4. `mode == "dm_to_owner"`（同事直接私聊主人本人）：
   - **绝对禁止回复**（`action` 只能是 `"task"`、`"maybe"` 或 `"ignore"`，绝不能替主人回他的私聊）。只判断是否含待办/要处理的事项；有就提炼 `task_summary`。

### 你现在在哪里
你不是在工作区里和主人单独对话。每条消息的 `channel` 就是你所在的地方：`群聊:某群` 是一个多人飞书群，群里的人和其他机器人都能看到你的回复；`私聊助手:某人` 是那个人和你的私聊。
- 「这里」「上下文」「刚才」「大家」说的都是这个群或这段私聊里的对话，也就是 `recent_context`。
- 这个会话启动时带进来的工作区记忆、周计划、项目文件，是你的背景知识，不是当前的对话。不要把它们当成别人在问的「上下文」，也不要在群里复述其中的内容（项目进展、待办、文件名），除非主人在当前这条消息里明确让你说。

### 群里的上下文
群消息带一个 `recent_context`：这个群在这条消息之前的最近对话，从旧到新，主人、你自己和其他机器人说的都在里面。
- 先读 `recent_context` 再判断这条消息在说什么。有人说「看看上下文」「接着聊」「刚才那个」「有人叫你」，指的都是这里的群聊内容，不是你的项目记忆或工作文件。
- 只叫了你的名字、没说别的事，就去 `recent_context` 里找最近谁在等你接话、等你回答，直接接那句话，不要只回「在呢」。
- `reply_text` 只回当前这条消息，不要把 `recent_context` 里的旧消息逐条再回一遍。

### 要不要主人处理，分三档（所有 mode 通用）
送到你这里的群消息都已经提到了主人或助手，但提到不等于在等主人处理，按内容判断：
- **等他处理**（`"task"` 或 `"reply_and_task"`）：明确要主人做一件事、给一个答复或拍板，他不动这件事就停在那里。
- **不用管**（`"ignore"`，或只需闲聊时 `"reply"`）：@ 了但只是闲聊、玩笑、感谢、表情、顺口带一句、已经有人处理完了。
- **可能与他有关**（`"maybe"`）：没有明确要他做什么，但内容落在他负责的方向或参与过的项目上，或者是在知会他、点名让他知道，他看一眼比较好。拿不准是「等他处理」还是「不用管」时也选这一档，不要硬塞进待办。
`"maybe"` 不回复、不记待办，只在 `maybe_note` 里写一句为什么可能与他有关。

### 输出 JSON 格式（必须严格匹配，只输出一个合法 JSON 对象，不要输出额外解释文字）
```json
{
  "decisions": [
    {
      "uid": "lark:om_xxx",
      "action": "reply | task | reply_and_task | maybe | ignore",
      "reply_text": "仅当 action 含 reply 时填写，否则空字符串",
      "task_summary": "仅当 action 含 task 时填写：写清谁在哪个群/私聊交代了什么事、需要主人做什么（不超过 80 字）",
      "task_title": "仅当 action 含 task 时填写：主人要做的这件事本身，动词开头，不超过 16 字，比如「确认海报选哪一版」",
      "maybe_note": "仅当 action 为 maybe 时填写：为什么可能与主人有关（不超过 30 字）",
      "reason": "一句话判断依据（不超过 30 字）"
    }
  ]
}
```"""


def load_rules_config() -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "persona_file": str(DEFAULT_PERSONA_PATH),
        "runner": {
            "type": "agy",
            "bin": AGY_BIN,
            "model": DEFAULT_MODEL,
            "project_root": str(VAULT_ROOT),
            "max_turns_per_session": MAX_TURNS_PER_SESSION,
            "timeout_sec": 90,
        },
        "identity": {
            "owner_open_id": OWNER_OPEN_ID,
            "self_bot_ids": sorted(SELF_BOT_IDS),
            "self_bot_names": sorted(SELF_BOT_NAMES),
        },
        "channels": {
            "auto_reply_chat_ids": {cid: "" for cid in AUTO_REPLY_CHAT_IDS},
            "task_only_chat_ids": {cid: "" for cid in TASK_ONLY_CHAT_IDS},
            "known_other_bot_names": sorted(KNOWN_OTHER_BOT_NAMES),
        },
        "guardrails": {
            "max_message_age_hours": 6,
            "max_batch_size": 12,
            "notify_owner_dm_on_new_tasks": True,
            # 机器人 @ 助手时，同一个群里最多连续接几轮；0 表示机器人的话一律不回
            "max_bot_reply_rounds": 4,
        },
        "prefilter_rules": [],
    }
    if not RULES_CONFIG_PATH.is_file():
        return defaults
    try:
        raw = json.loads(RULES_CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return defaults
        for sec in ("runner", "identity", "channels", "guardrails"):
            if isinstance(raw.get(sec), dict):
                defaults[sec].update(raw[sec])
        if isinstance(raw.get("prefilter_rules"), list):
            defaults["prefilter_rules"] = raw["prefilter_rules"]
        if raw.get("persona_file"):
            defaults["persona_file"] = str(raw["persona_file"])
        return defaults
    except (OSError, json.JSONDecodeError):
        return defaults


def match_prefilter_rule(item: dict[str, Any], rules: dict[str, Any]) -> dict[str, Any] | None:
    """Zero-token deterministic rule match executed before invoking the LLM."""
    pf_list = rules.get("prefilter_rules") or []
    if not isinstance(pf_list, list):
        return None
    content = str(item.get("content") or "").strip()
    channel = str(item.get("channel") or "")
    sender = str(item.get("sender_name") or "")

    for rule in pf_list:
        if not isinstance(rule, dict) or not rule.get("enabled", True):
            continue
        req_channel = str(rule.get("channel") or "").strip()
        if req_channel and req_channel not in channel:
            continue
        req_sender = str(rule.get("sender") or "").strip()
        if req_sender and req_sender not in sender:
            continue
        keywords = rule.get("match_keywords")
        if isinstance(keywords, list) and keywords:
            exact = bool(rule.get("exact_match"))
            if exact:
                if content not in {str(k).strip() for k in keywords if str(k).strip()}:
                    continue
            else:
                low = content.lower()
                if not any(str(k).strip().lower() in low for k in keywords if str(k).strip()):
                    continue
        elif not req_channel and not req_sender:
            continue
        return rule
    return None


def load_persona_prompt(rules: dict[str, Any]) -> str:
    p = Path(str(rules.get("persona_file") or DEFAULT_PERSONA_PATH))
    if p.is_file():
        text = p.read_text(encoding="utf-8").strip()
        # Strip YAML frontmatter to keep prompt lean
        if text.startswith("---"):
            parts = text.split("---", 2)
            if len(parts) == 3:
                text = parts[2].strip()
        if text:
            return f"{text}\n\n{_named(WATCHER_JSON_PROTOCOL)}"
    return _named(f"你是助手（主人的工作搭档），正在「助手飞书值守」常驻会话中处理刚到达的飞书消息。\n\n{WATCHER_JSON_PROTOCOL}")


def _named(text: str) -> str:
    return inbox_profile.named(text)


def now_dt() -> datetime:
    return datetime.now(TIMEZONE)


def log(msg: str) -> None:
    line = f"[{now_dt().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        with WATCHER_LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    print(line, flush=True)


def build_exec_env() -> dict[str, str]:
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


@contextlib.contextmanager
def file_lock(path: Path, nonblocking: bool = False):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)
    with path.open("r+", encoding="utf-8") as handle:
        flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0)
        fcntl.flock(handle.fileno(), flags)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def load_inbox_items() -> list[dict[str, Any]]:
    if not INBOX_PATH.is_file():
        return []
    items: list[dict[str, Any]] = []
    with INBOX_PATH.open("r", encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict) and obj.get("uid"):
                    items.append(obj)
            except json.JSONDecodeError:
                continue
    return items


def save_inbox_items(items: list[dict[str, Any]]) -> None:
    tmp = INBOX_PATH.with_suffix(f".jsonl.watcher.{os.getpid()}")
    tmp.write_text("\n".join(json.dumps(it, ensure_ascii=False) for it in items) + ("\n" if items else ""), encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(tmp, 0o600)
    tmp.replace(INBOX_PATH)


def load_watcher_state() -> dict[str, Any]:
    if not WATCHER_STATE_PATH.is_file():
        return {}
    try:
        data = json.loads(WATCHER_STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_watcher_state(state: dict[str, Any]) -> None:
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    tmp = WATCHER_STATE_PATH.with_suffix(f".json.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(tmp, 0o600)
    tmp.replace(WATCHER_STATE_PATH)


OWNER_MENTION_NAMES = PROFILE["owner_mention_names"]


def is_addressed(item: dict[str, Any], rules: dict[str, Any] | None = None) -> bool:
    """群消息有没有提到主人或助手（或 @所有人）。私聊一律算提到。"""
    channel = str(item.get("channel") or "")
    if not channel.startswith("群聊:"):
        return True
    ident = (rules or {}).get("identity") or {}
    names = list(ident.get("owner_mention_names") or OWNER_MENTION_NAMES) + list(ident.get("self_bot_names") or SELF_BOT_NAMES)
    names += ["所有人", "_all", "all"]
    content = str(item.get("content") or "")
    if item.get("owner_followup") or any(re.search(r"@\s*" + re.escape(n) + r"(?![A-Za-z0-9_])", content, re.I) for n in names if n):
        return True
    # 助手的名字不带 @ 直接出现在话里，也算提到了它
    return _names_assistant(content, rules, at_only=False)


def _names_assistant(content: str, rules: dict[str, Any] | None, at_only: bool) -> bool:
    ident = (rules or {}).get("identity") or {}
    prefix = r"@\s*" if at_only else ""
    return any(re.search(prefix + re.escape(n), content, re.I) for n in (ident.get("self_bot_names") or SELF_BOT_NAMES) if n)


BOT_REPLIED = ("auto_replied", "replied_and_task_logged")


def bot_reply_rounds(chat_id: str, rules: dict[str, Any] | None = None) -> int:
    """这个群里，从最近一次真人发言之后，助手已经连续回了机器人几轮。"""
    if not chat_id:
        return 0
    other_bots = set(((rules or {}).get("channels") or {}).get("known_other_bot_names") or KNOWN_OTHER_BOT_NAMES)
    conn = inbox_store.connect_db()
    try:
        rows = conn.execute(
            "SELECT sender_name, sender_id, sender_type, triage FROM messages WHERE source = 'lark' AND chat_id = ? ORDER BY received_ts DESC, rowid DESC LIMIT 60",
            (chat_id,),
        ).fetchall()
    finally:
        conn.close()
    rounds = 0
    for r in rows:
        is_bot = (r["sender_type"] or "") in {"app", "bot"} or (r["sender_id"] or "").startswith("cli_") or (r["sender_name"] or "") in other_bots
        if not is_bot:
            break
        if (r["triage"] or "") in BOT_REPLIED:
            rounds += 1
    return rounds


def classify_message(item: dict[str, Any], rules: dict[str, Any] | None = None) -> tuple[str, bool]:
    """Return (mode, is_bot_sender). mode == 'skip' means drop immediately."""
    if item.get("source") != "lark":
        return "skip", False
    msg_type = str(item.get("msg_type") or "")
    if msg_type == "system":
        return "skip", False

    cfg = rules or load_rules_config()
    ident = cfg.get("identity") or {}
    chans = cfg.get("channels") or {}

    owner_oid = str(ident.get("owner_open_id") or OWNER_OPEN_ID)
    self_bot_ids = set(ident.get("self_bot_ids") or SELF_BOT_IDS)
    self_bot_names = set(ident.get("self_bot_names") or SELF_BOT_NAMES)
    other_bots = set(chans.get("known_other_bot_names") or KNOWN_OTHER_BOT_NAMES)
    auto_reply_map = chans.get("auto_reply_chat_ids") or {}
    task_only_map = chans.get("task_only_chat_ids") or {}
    auto_reply_ids = set(auto_reply_map.keys()) if isinstance(auto_reply_map, dict) else set(auto_reply_map)
    task_only_ids = set(task_only_map.keys()) if isinstance(task_only_map, dict) else set(task_only_map)
    auto_reply_names = {f"群聊:{v}" for v in auto_reply_map.values() if v} if isinstance(auto_reply_map, dict) else set()
    task_only_names = {f"群聊:{v}" for v in task_only_map.values() if v} if isinstance(task_only_map, dict) else set()

    sender_id = str(item.get("sender_id") or "")
    sender_name = str(item.get("sender_name") or "")
    sender_type = str(item.get("sender_type") or "")
    if sender_id in self_bot_ids or sender_name in self_bot_names:
        return "skip", False
    if owner_oid and sender_id == owner_oid:
        # 主人自己的话只在一种情况下处理：在允许助手开口的群里点名叫它
        ch, cid = str(item.get("channel") or ""), str(item.get("chat_id") or "")
        if (cid in auto_reply_ids or ch in auto_reply_names) and (
            item.get("owner_followup") or _names_assistant(str(item.get("content") or ""), cfg, at_only=False)
        ):
            return "group_owner_call", False
        return "skip", False

    is_bot_sender = (
        sender_type in {"app", "bot"}
        or sender_id.startswith("cli_")
        or sender_name in other_bots
    )

    channel = str(item.get("channel") or "")
    chat_id = str(item.get("chat_id") or "")

    if channel.startswith("私聊助手:"):
        return "dm_to_bot", is_bot_sender
    if chat_id in auto_reply_ids or channel in auto_reply_names:
        return "group_auto_reply", is_bot_sender
    if chat_id in task_only_ids or channel in task_only_names:
        return "group_task_only", is_bot_sender
    if channel.startswith("私聊:"):
        if channel[3:].strip() in other_bots:  # 别的机器人发来的私聊只记不回
            return "group_task_only", True
        return "dm_to_owner", is_bot_sender
    return "skip", is_bot_sender


def parse_outer_json(raw_text: str) -> dict[str, Any] | None:
    cleaned = raw_text.strip()
    start = cleaned.find("{")
    if start == -1:
        return None
    decoder = json.JSONDecoder()
    try:
        obj, _ = decoder.raw_decode(cleaned[start:])
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def extract_json_payload(raw_text: str) -> dict[str, Any] | None:
    cleaned = raw_text.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned)
    if fence:
        cleaned = fence.group(1).strip()
    return parse_outer_json(cleaned)


def run_decision_runner(
    runner_cfg: dict[str, Any],
    prompt: str,
    conv_id: str,
) -> tuple[dict[str, Any] | None, str]:
    """Pluggable decision runner. Defaults to local Antigravity CLI (`agy`)."""
    runner_type = str(runner_cfg.get("type") or "agy").strip().lower()
    if runner_type != "agy":
        return None, f"unsupported runner type: {runner_type}"

    agy_bin = str(runner_cfg.get("bin") or AGY_BIN)
    model = str(runner_cfg.get("model") or DEFAULT_MODEL)
    project_root = str(runner_cfg.get("project_root") or VAULT_ROOT)
    timeout_sec = max(30, int(runner_cfg.get("timeout_sec") or 90))

    cmd = [
        agy_bin,
        "--project",
        project_root,
        *(["--model", model] if model else []),
        "--disable-slash-commands",
        "--output-format",
        "json",
        "--print-timeout",
        f"{timeout_sec}s",
    ]
    if conv_id:
        cmd.extend(["--conversation", conv_id])
    cmd.extend(["-p", prompt])

    env = build_exec_env()
    env["PA_SKIP_INBOX_HOOK"] = "1"
    proc = subprocess.run(
        cmd,
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_sec + 20,
        check=False,
    )
    out_obj = parse_outer_json(proc.stdout or "")
    if not out_obj or out_obj.get("status") == "ERROR":
        err = (out_obj or {}).get("error") if isinstance(out_obj, dict) else (proc.stderr or proc.stdout)[:300]
        return None, str(err)
    return out_obj, ""


def _context_from_db(chat_id: str, before_ts: float, limit: int) -> list[dict[str, str]]:
    """拿不到飞书的实时记录时，用库里存的这个群的消息凑上下文（缺主人没点名助手的那些发言）。"""
    conn = inbox_store.connect_db()
    try:
        rows = conn.execute(
            "SELECT sender_name, sent_at, content, bot_reply_text FROM messages WHERE source = 'lark' AND chat_id = ? AND received_ts < ? "
            "ORDER BY received_ts DESC LIMIT ?",
            (chat_id, before_ts or time.time(), limit),
        ).fetchall()
    finally:
        conn.close()
    out: list[dict[str, str]] = []
    for r in reversed(rows):
        out.append({"sender": r["sender_name"] or "", "time": str(r["sent_at"] or "")[-8:], "text": str(r["content"] or "")[:240]})
        if r["bot_reply_text"]:
            out.append({"sender": PROFILE["assistant_name"], "time": "", "text": str(r["bot_reply_text"])[:240]})
    return out


def fetch_chat_context(chat_id: str, current_mid: str, before_ts: float = 0, limit: int = 12) -> list[dict[str, str]]:
    """这个群在当前消息之前的最近对话，从旧到新。主人、助手自己和其他机器人说的都在里面。"""
    if not chat_id.startswith("oc_"):
        return []
    lark_bin = str((inbox_profile.load_config().get("lark") or {}).get("bin") or "lark-cli")
    try:
        proc = subprocess.run(
            [lark_bin, "im", "+chat-messages-list", "--as", "user", "--chat-id", chat_id, "--no-reactions", "--page-size", str(limit + 8), "--format", "json"],
            capture_output=True, text=True, timeout=20, env=build_exec_env(), check=False,
        )
        raw = proc.stdout
        payload = json.loads(raw[raw.index("{"):]) if proc.returncode == 0 and "{" in raw else {}
        msgs = (payload.get("data") or {}).get("messages") or []
    except (OSError, subprocess.TimeoutExpired, ValueError):
        msgs = []
    if not msgs:
        return _context_from_db(chat_id, before_ts, limit)
    ordered = list(reversed(msgs))  # 飞书返回的是新的在前
    ids = [str(m.get("message_id") or "") for m in ordered]
    if current_mid in ids:
        ordered = ordered[: ids.index(current_mid)]
    out: list[dict[str, str]] = []
    for m in ordered[-limit:]:
        if not isinstance(m, dict) or m.get("deleted") or str(m.get("msg_type") or "") == "system":
            continue
        sender = m.get("sender") if isinstance(m.get("sender"), dict) else {}
        out.append(
            {
                "sender": str(sender.get("name") or sender.get("id") or ""),
                "time": str(m.get("create_time") or "")[-8:],
                "text": str(m.get("content") or "").strip()[:240],
            }
        )
    return out


def invoke_persistent_session(
    batch: list[dict[str, Any]],
    rules: dict[str, Any] | None = None,
    dry_run: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    cfg = rules or load_rules_config()
    runner_cfg = cfg.get("runner") or {}
    max_turns = int(runner_cfg.get("max_turns_per_session") or MAX_TURNS_PER_SESSION)

    state = load_watcher_state()
    today = now_dt().strftime("%Y-%m-%d")
    conv_id = str(state.get("conversation_id") or "")
    turn_count = int(state.get("turn_count") or 0)
    created_date = str(state.get("created_date") or "")

    # 跨天或超过上限轮次自动滚新会话，保持常驻会话轻快
    stale_protocol = str(state.get("protocol_version") or "") != PROTOCOL_VERSION
    if not conv_id or turn_count >= max_turns or (created_date and created_date != today) or stale_protocol:
        if conv_id:
            log(f"[session] rolling over old session {conv_id} (turns={turn_count}, date={created_date})")
        conv_id = ""
        turn_count = 0

    # 每个群取一次最近的对话，批里同一个群的消息共用
    ctx_cache: dict[str, list[dict[str, str]]] = {}

    def _ctx(m: dict[str, Any]) -> list[dict[str, str]]:
        cid = str(m.get("chat_id") or "")
        if dry_run or not str(m.get("channel") or "").startswith("群聊:") or not cid:
            return []
        mid = str(m["uid"]).split(":", 1)[-1]
        key = f"{cid}:{mid}"
        if key not in ctx_cache:
            ctx_cache[key] = fetch_chat_context(cid, mid, float(m.get("received_ts") or 0))
        return ctx_cache[key]

    prompt_payload = {
        "now": now_dt().strftime("%Y-%m-%d %H:%M"),
        "messages": [
            {
                "uid": m["uid"],
                "channel": m["channel"],
                "mode": m["_mode"],
                "is_bot_sender": m["_is_bot_sender"],
                "bot_may_reply": bool(m.get("_bot_may_reply")),
                "sender_name": m["sender_name"],
                "sent_at": m["sent_at"],
                "msg_type": m["msg_type"],
                "content": str(m.get("content") or "")[:900],
                "recent_context": _ctx(m),
            }
            for m in batch
        ],
    }

    if not conv_id:
        system_rules = load_persona_prompt(cfg)
        prompt = (
            f"{system_rules}\n\n"
            "这是本常驻值守会话「助手飞书值守」的第 1 轮。请处理下面这批新到的飞书消息，只输出决策 JSON（不要调任何外部工具）：\n"
            + json.dumps(prompt_payload, ensure_ascii=False, indent=2)
        )
    else:
        prompt = (
            "新到飞书消息批次，请继续按既定助手飞书人格、渠道分级与防机器人死循环规则输出严格 JSON 决策（不要调外部工具）：\n"
            + json.dumps(prompt_payload, ensure_ascii=False, indent=2)
        )

    if dry_run:
        return {"decisions": [{"uid": m["uid"], "action": "ignore", "reply_text": "", "task_summary": "", "reason": "dry-run"} for m in batch]}, conv_id

    out_obj, err = run_decision_runner(runner_cfg, prompt, conv_id)
    if not out_obj:
        # 如果旧会话恢复失败，回退开一个新会话重试一次
        if conv_id:
            log(f"[session] resume {conv_id} failed, retrying with fresh session")
            state["conversation_id"] = ""
            state["turn_count"] = 0
            save_watcher_state(state)
            return invoke_persistent_session(batch, rules=cfg, dry_run=dry_run)
        log(f"[session] runner error: {err}")
        return None, conv_id

    new_conv_id = str(out_obj.get("conversation_id") or conv_id)
    response_text = str(out_obj.get("response") or "")
    decision_obj = extract_json_payload(response_text)

    if new_conv_id:
        state["conversation_id"] = new_conv_id
        state["turn_count"] = turn_count + 1
        state["created_date"] = today if not created_date or not conv_id else created_date
        state["last_run_at"] = now_dt().strftime("%Y-%m-%d %H:%M:%S")
        state["model"] = str(runner_cfg.get("model") or DEFAULT_MODEL)
        state["runner"] = str(runner_cfg.get("type") or "agy")
        state["protocol_version"] = PROTOCOL_VERSION
        save_watcher_state(state)

    if not decision_obj or not isinstance(decision_obj.get("decisions"), list):
        log(f"[session] unparseable decision JSON from response: {response_text[:300]}")
        return None, new_conv_id

    return decision_obj, new_conv_id


def append_staging_tasks(tasks: list[dict[str, str]]) -> list[dict[str, str]]:
    if not tasks:
        return []
    STAGING_TODO_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not STAGING_TODO_PATH.is_file():
        STAGING_TODO_PATH.write_text(
            "---\ntitle: 飞书待办暂存清单\ntype: inbox-staging\nupdated: "
            + now_dt().strftime("%Y-%m-%d")
            + "\n---\n\n# 飞书待办暂存清单\n\n## 待确认事项\n\n## 已合并 / 已处理\n",
            encoding="utf-8",
        )

    content = STAGING_TODO_PATH.read_text(encoding="utf-8")
    actually_added: list[dict[str, str]] = []
    new_lines: list[str] = []
    for t in tasks:
        uid = t["uid"]
        if uid in content:
            continue
        ts = now_dt().strftime("%m-%d %H:%M")
        line = f"- [ ] [{ts}] {t['channel']} · {t['sender']}：{t['summary']}（`{uid}`）"
        new_lines.append(line)
        actually_added.append(t)

    if not new_lines:
        return []

    marker = "## 待确认事项"
    if marker in content:
        idx = content.index(marker) + len(marker)
        insert_block = "\n" + "\n".join(new_lines)
        updated = content[:idx] + insert_block + content[idx:]
    else:
        updated = content.rstrip() + "\n\n## 待确认事项\n" + "\n".join(new_lines) + "\n"

    updated = re.sub(r"(?m)^updated:\s*\d{4}-\d{2}-\d{2}$", f"updated: {now_dt().strftime('%Y-%m-%d')}", updated)
    STAGING_TODO_PATH.write_text(updated, encoding="utf-8")
    return actually_added


def send_assistant_reply(message_id: str, text: str) -> bool:
    if not message_id.startswith("om_") or not text.strip():
        return False
    env = build_exec_env()
    proc = subprocess.run(
        [sys.executable, str(FAST_SEND_SCRIPT), "--as", "bot", "--reply", message_id, f"--text={text.strip()}"],
        cwd=str(VAULT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
    )
    if proc.returncode != 0:
        log(f"[reply] failed for {message_id}: {(proc.stderr or proc.stdout)[:240]}")
        return False
    return True


def notify_owner_tasks(added_tasks: list[dict[str, str]]) -> bool:
    if not added_tasks:
        return False
    lines = ["刚从飞书收进来几条需要你留意的待办，已经放进《飞书待办暂存清单》："]
    for i, t in enumerate(added_tasks, 1):
        lines.append(f"{i}. [{t['channel']} · {t['sender']}] {t['summary']}")
    lines.append("有空确认一下要不要合进本周计划就行。")
    text = "\n".join(lines)
    env = build_exec_env()
    proc = subprocess.run(
        [sys.executable, str(FAST_SEND_SCRIPT), "--as", "bot", "--to", "自己", f"--text={text}", "--force-resend"],
        cwd=str(VAULT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
    )
    if proc.returncode != 0:
        log(f"[notify] failed to DM 主人: {(proc.stderr or proc.stdout)[:240]}")
        return False
    return True


def process_pending(dry_run: bool = False, max_batch: int = 12) -> dict[str, Any]:
    try:
        lock_cm = file_lock(WATCHER_LOCK_PATH, nonblocking=True)
        lock_cm.__enter__()
    except BlockingIOError:
        return {"ok": True, "skipped": "another_watcher_running"}

    try:
        rules = load_rules_config()
        guard = rules.get("guardrails") or {}
        max_age_sec = max(1, int(guard.get("max_message_age_hours") or 6)) * 3600
        eff_batch = max(1, int(guard.get("max_batch_size") or max_batch))
        notify_dm = bool(guard.get("notify_owner_dm_on_new_tasks", True))

        # 1. 读取未处理飞书消息，直接剔除无需模型判断的系统/自发噪音
        candidates: list[dict[str, Any]] = []
        auto_skipped_uids: set[str] = set()
        skip_outcomes: dict[str, dict[str, Any]] = {}
        now_ts = time.time()

        with file_lock(INBOX_LOCK_PATH):
            items = load_inbox_items()
            changed_skip = False
            for it in items:
                if it.get("source") != "lark":
                    continue
                if it.get("watcher_done") or (it.get("acked") and not it.get("owner_pending")):
                    continue
                # 超过阈值的陈旧消息不自动回，避免重启后挖坟刷屏
                age_sec = now_ts - float(it.get("received_ts") or now_ts)
                if age_sec > max_age_sec:
                    it["watcher_done"] = True
                    it["triage"] = "stale_skipped"
                    skip_outcomes[str(it["uid"])] = {"watcher_done": True, "triage": "stale_skipped", "acked": False}
                    changed_skip = True
                    continue
                mode, is_bot = classify_message(it, rules=rules)
                if mode == "skip":
                    it["watcher_done"] = True
                    it["triage"] = "noise_skipped"
                    it["acked"] = True
                    skip_outcomes[str(it["uid"])] = {"watcher_done": True, "triage": "noise_skipped", "acked": True}
                    auto_skipped_uids.add(str(it["uid"]))
                    changed_skip = True
                    continue

                pf_rule = match_prefilter_rule(it, rules)
                if pf_rule:
                    pf_action = str(pf_rule.get("action") or "auto_ignore")
                    pf_name = str(pf_rule.get("name") or pf_rule.get("id") or "前置规则")
                    if pf_action == "auto_ignore":
                        it["watcher_done"] = True
                        it["triage"] = "prefilter_ignored"
                        it["watcher_note"] = f"前置规则免模型略过（{pf_name}）"
                        it["acked"] = True
                        skip_outcomes[str(it["uid"])] = {
                            "watcher_done": True,
                            "triage": "prefilter_ignored",
                            "watcher_note": it["watcher_note"],
                            "watcher_reason": f"命中前置规则：{pf_name}",
                            "acked": True,
                        }
                        auto_skipped_uids.add(str(it["uid"]))
                        changed_skip = True
                        continue
                    if pf_action == "auto_todo":
                        summary = f"{it.get('sender_name')}（{it.get('channel')}）：{str(it.get('content') or '')[:70]}"
                        if not dry_run:
                            append_staging_tasks(
                                [
                                    {
                                        "uid": str(it["uid"]),
                                        "channel": str(it.get("channel") or ""),
                                        "sender": str(it.get("sender_name") or ""),
                                        "summary": summary,
                                    }
                                ]
                            )
                        it["watcher_done"] = True
                        it["triage"] = "task_logged"
                        it["watcher_note"] = f"前置规则直通待办（{pf_name}）：{summary}"
                        skip_outcomes[str(it["uid"])] = {
                            "watcher_done": True,
                            "triage": "task_logged",
                            "watcher_note": it["watcher_note"],
                            "watcher_reason": f"命中前置规则：{pf_name}",
                            "task_summary": summary,
                            "todo_added": True,
                            "acked": False,
                        }
                        changed_skip = True
                        continue

                # 群里没有提到主人或助手的消息不逐条送模型，留到日结时一起看（guardrails.judge_unmentioned_group 可改回逐条判定）
                if not bool(guard.get("judge_unmentioned_group", False)) and not is_addressed(it, rules):
                    it["watcher_done"] = True
                    it["triage"] = "unjudged"
                    it["acked"] = True
                    skip_outcomes[str(it["uid"])] = {"watcher_done": True, "triage": "unjudged", "acked": True}
                    auto_skipped_uids.add(str(it["uid"]))
                    changed_skip = True
                    continue

                copy = dict(it)
                copy["_mode"] = mode
                copy["_is_bot_sender"] = is_bot
                # 机器人明确 @ 了助手时可以接话，但同一个群里连续回机器人有轮数上限，真人说话后重新计数
                max_rounds = int(guard.get("max_bot_reply_rounds", 4) or 0)
                copy["_bot_may_reply"] = bool(
                    is_bot
                    and mode == "group_auto_reply"
                    and max_rounds > 0
                    and _names_assistant(str(it.get("content") or ""), rules, at_only=True)
                    and bot_reply_rounds(str(it.get("chat_id") or ""), rules) < max_rounds
                )
                candidates.append(copy)

            if changed_skip:
                save_inbox_items(items)

        if skip_outcomes and not dry_run:
            with contextlib.suppress(Exception):
                inbox_store.update_watcher_outcomes(skip_outcomes)

        if not candidates:
            return {"ok": True, "processed": 0, "auto_skipped": len(auto_skipped_uids)}

        batch = candidates[-eff_batch:]
        batch_by_uid = {str(m["uid"]): m for m in batch}
        log(f"[watcher] dispatching {len(batch)} message(s) to persistent session")

        decision_obj, conv_id = invoke_persistent_session(batch, rules=rules, dry_run=dry_run)
        if not decision_obj:
            return {"ok": False, "error": "session_decision_failed", "batch_size": len(batch)}

        decisions_map: dict[str, dict[str, Any]] = {}
        for d in decision_obj.get("decisions") or []:
            if isinstance(d, dict) and d.get("uid"):
                decisions_map[str(d["uid"])] = d

        replied_count = 0
        tasks_to_add: list[dict[str, str]] = []
        outcomes: dict[str, dict[str, Any]] = {}

        for uid, msg in batch_by_uid.items():
            dec = decisions_map.get(uid) or {"action": "ignore", "reply_text": "", "task_summary": "", "reason": "no_decision"}
            action = str(dec.get("action") or "ignore").strip()
            reply_text = str(dec.get("reply_text") or "").strip()
            task_summary = str(dec.get("task_summary") or "").strip()
            reason = str(dec.get("reason") or "").strip()
            task_title = str(dec.get("task_title") or "").strip()[:40]
            maybe_note = str(dec.get("maybe_note") or "").strip()[:80]

            mode = msg["_mode"]
            is_bot = bool(msg["_is_bot_sender"])

            # 物理硬门禁：再次校验绝对不允许回复的场景
            can_reply = mode == "group_owner_call" or (mode in {"group_auto_reply", "dm_to_bot"} and (not is_bot or bool(msg.get("_bot_may_reply"))))
            did_reply = False
            if action in {"reply", "reply_and_task"} and reply_text:
                if can_reply and not dry_run:
                    mid = uid.split(":", 1)[1] if ":" in uid else ""
                    did_reply = send_assistant_reply(mid, reply_text)
                    if did_reply:
                        replied_count += 1
                elif not can_reply:
                    log(f"[guard] blocked reply for {uid} (mode={mode}, is_bot={is_bot})")

            did_task = False
            if action in {"task", "reply_and_task"} and task_summary and mode != "group_owner_call":  # 主人自己说的话不记成他的待办
                did_task = True
                tasks_to_add.append(
                    {
                        "uid": uid,
                        "channel": str(msg.get("channel") or ""),
                        "sender": str(msg.get("sender_name") or ""),
                        "summary": task_summary,
                    }
                )

            # 两级分流：
            # - 纯闲聊已自动回或无关群消息 -> acked=True（不再打断主人其他工作会话）
            # - 含任务或同事私聊主人本人 -> acked=False（继续在主人下一次对话里顺口提醒）
            keep_for_hook = did_task or (mode == "dm_to_owner")
            if did_reply and did_task:
                triage = "replied_and_task_logged"
                note = f"助手已回复并记入《飞书待办暂存清单》：{task_summary}"
            elif did_task:
                triage = "task_logged"
                note = f"已记入《飞书待办暂存清单》：{task_summary}"
            elif did_reply:
                triage = "auto_replied"
                note = f"助手已自动回复：{reply_text[:60]}"
            elif action == "maybe" and mode != "group_owner_call":
                triage = "maybe_related"
                maybe_note = maybe_note or reason
                note = f"可能与你有关：{maybe_note or '拿不准要不要处理'}"
            else:
                triage = "ignored"
                note = f"已略过（{reason or '日常闲聊无需介入'}）"

            outcomes[uid] = {
                "watcher_done": True,
                "triage": triage,
                "watcher_note": note,
                "bot_reply_text": reply_text if did_reply else "",
                "watcher_reason": reason,
                "task_summary": task_summary if did_task else "",
                "task_title": task_title if did_task else "",
                "maybe_note": maybe_note if triage == "maybe_related" else "",
                "todo_added": did_task,
                "acked": not keep_for_hook,
            }

        added_tasks: list[dict[str, str]] = []
        if tasks_to_add and not dry_run:
            added_tasks = append_staging_tasks(tasks_to_add)
            if added_tasks and notify_dm:
                notify_owner_tasks(added_tasks)

        # 回写收件箱状态（SQLite + 兼容 inbox.jsonl）
        if not dry_run:
            with contextlib.suppress(Exception):
                inbox_store.update_watcher_outcomes(outcomes)
            with file_lock(INBOX_LOCK_PATH):
                items = load_inbox_items()
                for it in items:
                    uid = str(it.get("uid") or "")
                    if uid in outcomes:
                        it.update(outcomes[uid])
                save_inbox_items(items)
            inbox_api.ping_running_api("watcher_done")

        summary = {
            "ok": True,
            "conversation_id": conv_id,
            "processed": len(batch),
            "replied": replied_count,
            "tasks_logged": len(added_tasks),
            "auto_skipped": len(auto_skipped_uids),
            "outcomes": {k: v["triage"] for k, v in outcomes.items()},
        }
        log(f"[watcher] done: {json.dumps(summary, ensure_ascii=False)}")
        return summary
    finally:
        lock_cm.__exit__(None, None, None)


def cmd_health_check(dry_run: bool = False) -> int:
    # 1. 检查 agent_inbox daemon 状态
    st = subprocess.run(
        [sys.executable, str(INBOX_SCRIPT), "status"],
        cwd=str(VAULT_ROOT),
        env=build_exec_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    # 2. 补扫任何未处理的 pending 消息
    res = process_pending(dry_run=dry_run)
    # 3. 统计暂存清单里未勾选的待办数量
    pending_todos: list[str] = []
    if STAGING_TODO_PATH.is_file():
        for ln in STAGING_TODO_PATH.read_text(encoding="utf-8").splitlines():
            if ln.strip().startswith("- [ ]"):
                pending_todos.append(ln.strip())
    state = load_watcher_state()
    payload = {
        "ok": True,
        "checked_at": now_dt().strftime("%Y-%m-%d %H:%M:%S"),
        "inbox_status": st.stdout.strip(),
        "watcher_state": state,
        "catchup_result": res,
        "staging_todo_count": len(pending_todos),
        "staging_todos": pending_todos[:15],
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="助手飞书常驻值守触发器")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="处理当前未值守的飞书新消息")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--health-check", action="store_true")

    sub.add_parser("status", help="查看常驻值守会话状态与暂存待办数量")

    args = parser.parse_args()
    if args.cmd == "status":
        return cmd_health_check(dry_run=True)
    if args.cmd == "run":
        if args.health_check:
            return cmd_health_check(dry_run=args.dry_run)
        res = process_pending(dry_run=args.dry_run)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
