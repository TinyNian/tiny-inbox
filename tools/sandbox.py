#!/usr/bin/env python3
"""演示和开发用的沙盒后台。

在临时目录里起一份全新的收件箱（不碰 ~/.agent-inbox），灌进一批虚构的消息，接口和真的一样。
回复、拉起外部助手换成假实现，只在终端打印一行，不会真的发出任何东西。
改界面、写新来源、想先看看长什么样，都用它。

用法：python3 tools/sandbox.py [端口，默认 18799] [--empty 不灌演示数据]
  独立网页端        http://127.0.0.1:18799/?token=sandbox
  模拟侧边栏宿主    http://127.0.0.1:18799/_host.html
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ARGS = [a for a in sys.argv[1:] if not a.startswith("--")]
PORT = int(ARGS[0]) if ARGS else 18799
TOKEN = "sandbox"

box = Path(tempfile.mkdtemp(prefix="tiny-inbox-sandbox-"))
os.environ["HOME"] = str(box)
(box / ".agent-inbox").mkdir()
(box / ".agent-inbox" / "config.json").write_text(
    json.dumps(
        {"profile": {"owner_name": "林夏", "assistant_name": "小栗", "owner_mention_names": ["林夏"], "workspace_root": str(box)}},
        ensure_ascii=False,
        indent=2,
    ),
    encoding="utf-8",
)
sys.path.insert(0, str(REPO / "core"))

import inbox_api  # noqa: E402
import inbox_sources  # noqa: E402
import inbox_store  # noqa: E402

inbox_store.init_db()


def seed() -> None:
    now = time.time()
    n = 0

    def lark(mins: float, channel: str, chat: str, who: str, text: str, **kw) -> str:
        nonlocal n
        n += 1
        uid = f"lark:om_demo{n:03d}"
        ts = now - mins * 60
        extra = {k: kw.pop(k) for k in ("task_title", "maybe_note") if k in kw}
        inbox_store.upsert_message(
            {
                "uid": uid, "source": "lark", "channel": channel, "chat_id": chat, "message_id": f"om_demo{n:03d}",
                "sender_name": who, "sender_id": f"ou_demo_{abs(hash(who)) % 9999:04d}", "sender_type": "user",
                "content": text, "msg_type": "text", "received_ts": ts,
                "sent_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)),
                "acked": kw.pop("acked", True), "watcher_done": True, **kw,
            }
        )
        if extra:
            conn = inbox_store.connect_db()
            conn.execute(f"UPDATE messages SET {', '.join(k + ' = ?' for k in extra)} WHERE uid = ?", [*extra.values(), uid])
            conn.commit()
            conn.close()
        return uid

    g1, g2 = ("群聊:产品设计群", "oc_demo_design"), ("群聊:周会同步群", "oc_demo_weekly")
    lark(410, *g1, "陈默", "早，新版首页的走查表我放到共享盘了", triage="unjudged")
    lark(400, *g1, "周宁", "收到，我下午过一遍", triage="unjudged")
    lark(330, *g1, "陈默", "@林夏 首页第二屏的配色定了吗？开发那边今天要切图", acked=False, triage="task_logged", todo_added=True,
         task_summary="陈默在产品设计群问首页第二屏配色是否已定，开发今天要切图，待林夏确认配色", task_title="确认首页第二屏配色", watcher_note="已记入待办")
    lark(300, *g1, "周宁", "@小栗 上周的走查结论在哪份文档里？", triage="auto_replied",
         bot_reply_text="在共享盘「走查记录」文件夹里，文件名是 0612 首页走查结论，第三节是待改清单。", watcher_note="助手已自动回复")
    lark(250, *g1, "周宁", "@林夏 哈哈哈这个表情包太像你了", triage="ignored", watcher_reason="闲聊，不需要处理")
    lark(180, *g2, "吴桐", "@林夏 周五的评审要不要把动效方案也带上？我这边可以多留二十分钟", triage="maybe_related",
         maybe_note="问评审要不要加动效方案，没有明确要你答复")
    lark(175, *g2, "吴桐", "另外会议室改到三楼了", triage="unjudged")
    lark(120, "私聊:陈默", "ou_demo_dm1", "陈默", "图标那批我导出来了，你有空看一眼尺寸对不对", acked=False, triage="task_logged", todo_added=True,
         task_summary="陈默私聊说图标已导出，待林夏检查尺寸", task_title="检查陈默导出的图标尺寸", watcher_note="已记入待办")
    lark(60, "私聊助手:周宁", "ou_demo_dm2", "周宁", "小栗，帮我问下林夏明天上午在不在", triage="replied_and_task_logged", todo_added=True,
         bot_reply_text="我记下了，等她回复后告诉你。", task_summary="周宁托小栗问林夏明天上午在不在", task_title="回复周宁明天上午是否在", watcher_note="助手已回复并记入待办")
    lark(12, *g1, "陈默", "切图的事不急了，开发说明早再给也行", triage="unjudged")

    for i, (mins, sender, subj, body) in enumerate(
        [
            (500, "设计周刊 <weekly@example.com>", "本周设计精选：排版里的留白", "这一期聊三件事：留白怎么量、标题和正文的字号比、以及一个只用两种字重的案例。"),
            (90, "王老师 <wang@example.com>", "下周分享的提纲", "林夏好，\n\n下周分享的提纲我看过了，第二部分可以再具体一些，最好带一个实际例子。周三前改完发我就行。\n\n王"),
        ]
    ):
        ts = now - mins * 60
        inbox_store.upsert_message(
            {
                "uid": f"mail_demo:{i}", "source": "mail_demo", "account": "linxia@example.com", "channel": "邮件", "message_id": f"demo{i}",
                "sender_name": sender, "subject": subj, "content": body, "msg_type": "mail", "received_ts": ts,
                "sent_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)), "acked": i == 0, "watcher_done": True,
            }
        )

    inbox_sources.ingest(
        "rss",
        [
            {"id": "p1", "channel": "示例博客", "title": "把常用的检查写成脚本", "text": "每次交付前都要手动点一遍的检查，值得花半小时写成脚本。", "url": "https://example.com/p1", "author": "示例作者", "ts": now - 800 * 60},
            {"id": "p2", "channel": "示例博客", "title": "一个周末做完的小工具", "text": "记录一下这个小工具从想法到上线的过程。", "url": "https://example.com/p2", "author": "示例作者", "ts": now - 200 * 60},
        ],
        label="订阅",
    )
    inbox_store.add_action("digest", "整理了昨天的日结", "产品设计群 3 件事需要你留意，已标出", source="收件箱")
    inbox_store.add_action("collect", "采集了示例后台昨天的数据", "播放 1.2 万，新增关注 86", source="示例后台")


if "--empty" not in sys.argv:
    seed()

SENT: list[dict] = []


def fake_reply(uid: str, body: str, identity: str = "user") -> dict:
    msg = inbox_store.get_message_detail(uid)
    if not msg:
        return {"ok": False, "error": "找不到该消息"}
    if not body.strip():
        return {"ok": False, "error": "回复内容不能为空"}
    channel = str(msg.get("channel") or "")
    if channel.startswith("私聊助手:"):
        identity = "bot"
    elif channel.startswith("私聊:"):
        identity = "user"
    rec = inbox_store.add_reply_record(uid, identity, "小栗" if identity == "bot" else "林夏", body.strip(), external_id="sandbox")
    SENT.append({"uid": uid, "identity": identity, "body": body.strip()})
    print(f"[沙盒] 没有真的发送：以 {identity} 身份回复 {uid}，{len(body.strip())} 字", flush=True)
    inbox_api.publish_update("replied")
    return {"ok": True, "reply": rec, "identity": identity, "sandbox": True}


def fake_launch(target: str, prompt: str) -> dict:
    print(f"[沙盒] 没有真的拉起 {target}，提示词 {len(prompt)} 字", flush=True)
    return {"ok": True, "target": target, "sandbox": True}


inbox_api.send_reply_for_message = fake_reply
inbox_api.launch_external_harness = fake_launch

# /_host.html 是模拟侧边栏宿主的测试页，用来看插件轻弹窗；/_client.js 是插件注入宿主的脚本
EXTRA = {
    "/_host.html": (Path(__file__).with_name("host_sim.html"), "text/html; charset=utf-8"),
    "/_client.js": (REPO / "plugin/src/client.js", "application/javascript; charset=utf-8"),
}
Base = inbox_api.make_handler(TOKEN, lambda: {"ok": True, "sandbox": True})


class Handler(Base):
    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path in EXTRA:
            self._send_static(*EXTRA[path])
            return
        super().do_GET()


server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
print(f"沙盒后台 http://127.0.0.1:{PORT}/?token={TOKEN}\n模拟宿主 http://127.0.0.1:{PORT}/_host.html\n数据在 {box}", flush=True)
try:
    server.serve_forever()
except KeyboardInterrupt:
    pass
