#!/bin/bash
# 把这个仓库接到本机：生成配置、放好示例文件、挂上 Antigravity 插件、装一个 tiny-inbox 命令。
# 不启动后台、不改任何已有的配置文件，可以重复运行。
set -euo pipefail
REPO="$(cd "$(dirname "$0")" && pwd)"
DATA="$HOME/.agent-inbox"

command -v python3 >/dev/null || { echo "需要 python3（3.10 以上）"; exit 1; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || { echo "python3 版本要 3.10 以上"; exit 1; }

mkdir -p "$DATA" && chmod 700 "$DATA"
[ -f "$DATA/config.json" ] || python3 "$REPO/core/agent_inbox.py" init-config
[ -f "$DATA/rules.json" ] || cp "$REPO/config/rules.example.json" "$DATA/rules.json"
[ -f "$DATA/persona.md" ] || cp "$REPO/config/persona.example.md" "$DATA/persona.md"

mkdir -p "$HOME/.local/bin"
cat > "$HOME/.local/bin/tiny-inbox" <<WRAP
#!/bin/bash
exec python3 "$REPO/core/agent_inbox.py" "\$@"
WRAP
chmod +x "$HOME/.local/bin/tiny-inbox"

PLUGINS="$HOME/.gemini/config/plugins"
if [ -d "$HOME/.gemini" ]; then
  mkdir -p "$PLUGINS"
  if [ -e "$PLUGINS/tiny-inbox" ] && [ ! -L "$PLUGINS/tiny-inbox" ]; then
    echo "插件目录 $PLUGINS/tiny-inbox 已经存在且不是软链，没有动它"
  else
    ln -sfn "$REPO/plugin" "$PLUGINS/tiny-inbox"
    echo "Antigravity 插件已挂到 $PLUGINS/tiny-inbox，重启 Antigravity 后生效"
  fi
else
  echo "没找到 ~/.gemini，跳过 Antigravity 插件（独立网页端不受影响）"
fi

echo
echo "装好了。接下来："
echo "  1. 编辑 $DATA/config.json 的 profile，以及 rules.json、persona.md（见 SETUP.md）"
echo "  2. tiny-inbox install-launchd   启动后台"
echo "  3. tiny-inbox open-ui           打开独立网页端"
echo "先看看长什么样：python3 $REPO/tools/sandbox.py"
