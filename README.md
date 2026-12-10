# Tiny Inbox

本机运行的个人收件箱。把飞书群聊和私聊、邮箱、以及任何你想接的信息来源收到一个 SQLite 库里，按会话聚合，由你自己的 AI 助手值守：能回的替你回，要你处理的记成待办，拿不准的单独列出来。数据都在本机 `~/.agent-inbox/`，不上传。

![档案主题的主页](docs/images/home-archive.png)

![麻薯主题的主页](docs/images/home-mochi.png)

![麻薯主题的白桃配色](docs/images/home-mochi-peach.png)

截图里是 `tools/sandbox.py` 的虚构数据。

## 它做什么

- **一个地方看所有消息**：飞书群聊、私聊、IMAP/SMTP 邮箱（含 Gmail）、通过接口投进来的条目（RSS、X、定时采集的结果等），按会话排在一起。
- **助手值守**：群里提到你或助手的消息、发给你的私聊，逐条交给模型判断，分三档：等你处理（记成待办，带一个短标题）、不用管、可能与你有关。群里没提到你的消息不逐条判断，留到日结时一起总结。
- **助手经手记录**：助手一天替你回了谁、记了哪件待办、办了别的什么，都在「经手」页按时间列出来。
- **直接处理**：在收件箱里回复、标已读、归档、转待办，或者把一条消息连同上下文交给一个新的 agent 会话。
- **两个入口，一套界面**：Antigravity 左侧导航里的轻弹窗，和浏览器里的独立网页端。两套主题：档案、麻薯。

## 先看看长什么样

不需要任何配置，起一个带虚构数据的沙盒：

```bash
python3 tools/sandbox.py
```

然后打开 `http://127.0.0.1:18799/?token=sandbox`。沙盒用临时目录，不碰你的真实数据，回复也不会真的发出去。

## 安装

要求：macOS、Python 3.10 以上。飞书通道需要 [lark-cli](https://github.com/larksuite/cli) 并已登录；助手值守目前通过 Antigravity 的命令行 `agy` 调模型。两者都没有时，邮箱、条目流和界面照常可用。

```bash
git clone https://github.com/TinyNian/tiny-inbox.git
```

```bash
cd tiny-inbox && ./install.sh
```

`install.sh` 生成 `~/.agent-inbox/` 下的配置、把插件挂进 Antigravity、装一个 `tiny-inbox` 命令。之后要填你自己的称呼、助手名字、飞书 ID 和允许助手开口的群，步骤在 [SETUP.md](SETUP.md)。

SETUP.md 是写给 agent 读的。把这句话交给你的 agent 就行：

> 读一下这个仓库的 SETUP.md，帮我把 Tiny Inbox 装好。

## 开发自己的东西

三个地方可以接：

| 想做什么 | 接哪里 |
|----------|--------|
| 接一个新的信息来源（RSS、Telegram、某个后台的数据） | 只读的往 `POST /api/ingest` 投条目；要回复的写一个来源适配器 |
| 让自己的 agent 或脚本读写收件箱 | 本机 HTTP 接口、`tiny-inbox` 命令、MCP 服务 |
| 把界面放进别的宿主（另一个 IDE、桌面应用、浏览器扩展） | `TinyInboxCore.mount(root, opts)` |

接口说明和例子在 [docs/DEVELOPING.md](docs/DEVELOPING.md)。

助手值守的判定流程、每次给模型带什么、怎样让它知道自己在哪个对话里，在 [docs/WATCHER.md](docs/WATCHER.md)。

## 目录

```
core/      消息内核（Python，只用标准库）：存储、接口服务、会话聚合、来源适配器、飞书值守、邮箱
plugin/    Antigravity 插件和共用界面（plugin/ui 同时是独立网页端）
config/    规则、人格、邮箱账号的示例
tools/     沙盒后台和模拟宿主页
docs/      开发说明
```

## 现在的限制

- 只在 macOS 上用过：后台用 launchd，拉起终端用 osascript。
- 助手值守的模型调用只支持 `agy`，换别的要改 `core/feishu_watcher.py` 里的 `run_decision_runner`。
- 时区写死 `Asia/Shanghai`。
- 回复、图片代取、头像三处在 `core/inbox_api.py` 里仍按飞书和邮箱直接分支，没有走来源适配器。
- 没有自动化测试。

## 许可

MIT
