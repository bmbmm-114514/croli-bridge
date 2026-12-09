#!/usr/bin/env bash
# systemd 启动包装
exec python3 "$HOME/.local/share/croli-desktop/croli_gateway.py" --host 127.0.0.1
