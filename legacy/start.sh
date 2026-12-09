#!/bin/bash
# Croli bridge 启动脚本（含环境准备）
set -u
export HOME="${HOME:-/home/bm}"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"
export PATH="$HOME/.npm-global/bin:$HOME/.local/bin:$PATH"

# 确保 keyring 解锁（设备私钥在这里）
if ! pgrep -f gnome-keyring-daemon > /dev/null; then
  pkill -f gnome-keyring-daemon 2>/dev/null
  sleep 1
  # 密码从环境变量读，不要写死在这里
  if [ -n "${CROLI_KEYRING_PASS:-}" ]; then
    eval "$(echo -n "$CROLI_KEYRING_PASS" | gnome-keyring-daemon --unlock --components=secrets 2>/dev/null)" || true
    sleep 2
  fi
fi

exec python3 "$HOME/croli-bridge/croli_bridge_v2.py"
