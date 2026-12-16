#!/usr/bin/env bash
# 把监控安装成 macOS LaunchAgent，登录后自动运行、异常退出自动拉起。
set -euo pipefail

BASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LABEL="local.bili-monitor"
DOMAIN="gui/$(id -u)"
AGENT_DIR="$HOME/Library/LaunchAgents"
PLIST="$AGENT_DIR/$LABEL.plist"
PYTHON="$(command -v python3 || true)"

usage() {
  echo "用法：bash service.sh install|uninstall|status"
}

require_python() {
  if [[ -z "$PYTHON" ]]; then
    echo "找不到 python3，请先确认 Python 3 在 PATH 中。" >&2
    exit 1
  fi
}

install_service() {
  require_python
  mkdir -p "$AGENT_DIR" "$BASE_DIR/logs"

  "$PYTHON" - "$PLIST" "$BASE_DIR" "$PYTHON" <<'PY'
import json
import plistlib
import sys
from pathlib import Path

plist_path = Path(sys.argv[1])
base_dir = Path(sys.argv[2])
python = sys.argv[3]

config_path = base_dir / "config.json"
if not config_path.is_file():
    raise SystemExit(f"缺少配置文件：{config_path}")
try:
    config = json.loads(config_path.read_text(encoding="utf-8"))
except json.JSONDecodeError as exc:
    raise SystemExit(f"config.json 不是有效 JSON：{exc}") from exc
if not config.get("rooms"):
    raise SystemExit("config.json 里的 rooms 还是空的，请先填入直播间再安装服务。")

data = {
    "Label": "local.bili-monitor",
    "ProgramArguments": [python, str(base_dir / "bili_monitor.py")],
    "WorkingDirectory": str(base_dir),
    "EnvironmentVariables": {"PYTHONUNBUFFERED": "1"},
    "RunAtLoad": True,
    "KeepAlive": True,
    "ThrottleInterval": 30,
    "ProcessType": "Background",
    "StandardOutPath": str(base_dir / "logs" / "launchd.out.log"),
    "StandardErrorPath": str(base_dir / "logs" / "launchd.err.log"),
}

with open(plist_path, "wb") as handle:
    plistlib.dump(data, handle)
print(f"已生成 {plist_path}")
PY

  launchctl bootout "$DOMAIN/$LABEL" >/dev/null 2>&1 || true
  launchctl bootstrap "$DOMAIN" "$PLIST"
  echo "已安装并启动。用 bash service.sh status 查看状态，日志在 logs/。"
}

uninstall_service() {
  launchctl bootout "$DOMAIN/$LABEL" >/dev/null 2>&1 || true
  rm -f "$PLIST"
  echo "已卸载后台服务。"
}

status_service() {
  if launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; then
    launchctl print "$DOMAIN/$LABEL" | grep -E '^\s*(state|pid) =' || true
  else
    echo "未安装或未运行。"
  fi
}

case "${1:-}" in
  install) install_service ;;
  uninstall) uninstall_service ;;
  status) status_service ;;
  *) usage; exit 2 ;;
esac
