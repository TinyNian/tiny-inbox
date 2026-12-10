#!/usr/bin/env python3
"""这份收件箱是谁的：称呼、工作区、各个配置文件放在哪。

所有个人信息都放在数据目录 ~/.agent-inbox/ 里，代码里不写任何人的名字、ID 或目录：
  config.json   通道开关和 profile（主人称呼、助手名字、群里怎么 @ 主人、工作区目录、待办记到哪）
  rules.json    值守规则（哪些群允许助手回复、哪些只记待办、机器人 ID）
  persona.md    助手值守时的人格
  contacts.json 发飞书消息时用的联系人别名
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

DATA_DIR = Path.home() / ".agent-inbox"
CONFIG_PATH = DATA_DIR / "config.json"
RULES_PATH = DATA_DIR / "rules.json"
PERSONA_PATH = DATA_DIR / "persona.md"
EVAL_CASES_PATH = DATA_DIR / "eval-cases.md"
CONTACTS_PATH = DATA_DIR / "contacts.json"
CORE_DIR = Path(__file__).resolve().parent

DEFAULT_OWNER = "主人"
DEFAULT_ASSISTANT = "助手"


def load_config() -> dict[str, Any]:
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def profile() -> dict[str, Any]:
    cfg = load_config().get("profile") or {}
    owner = str(cfg.get("owner_name") or DEFAULT_OWNER)
    return {
        "owner_name": owner,
        "assistant_name": str(cfg.get("assistant_name") or DEFAULT_ASSISTANT),
        # 主人在群里会被怎样 @ 到，值守用它判断一条群消息有没有提到主人
        "owner_mention_names": [str(n) for n in (cfg.get("owner_mention_names") or [owner])],
        # 工作区：交给助手的新会话在这个目录里启动，待办清单的相对路径也从这里算
        "workspace_root": str(Path(str(cfg.get("workspace_root") or Path.home())).expanduser()),
        # 待办清单：助手记下的待办同时写进这个 Markdown 文件，相对路径从工作区算
        "todo_staging_file": str(cfg.get("todo_staging_file") or "inbox-todos.md"),
        "cli": str(CORE_DIR / "agent_inbox.py"),
    }


def workspace_root() -> Path:
    return Path(profile()["workspace_root"])


def todo_file() -> Path:
    p = Path(profile()["todo_staging_file"]).expanduser()
    return p if p.is_absolute() else workspace_root() / p


def named(text: str) -> str:
    """代码里的提示词和界面文案按「主人」「助手」写，输出前换成配置里的名字。"""
    p = profile()
    if p["owner_name"] != DEFAULT_OWNER:
        text = text.replace(DEFAULT_OWNER, p["owner_name"])
    if p["assistant_name"] != DEFAULT_ASSISTANT:
        text = text.replace(DEFAULT_ASSISTANT, p["assistant_name"])
    return text
