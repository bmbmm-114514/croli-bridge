#!/usr/bin/env bash
# Croli 桌面版一键安装
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PYTHON:-python3}"

echo "=== Croli 桌面网关安装 ==="
echo

command -v "$PY" >/dev/null || { echo "❌ 没找到 $PY"; exit 1; }
echo "Python: $($PY -V 2>&1)"

echo
echo "[1/3] 检查 cryptography…"
if $PY -c "import cryptography" 2>/dev/null; then
  echo "  ✅ 已安装"
else
  echo "  安装中…"
  $PY -m pip install --user cryptography || {
    echo "  ⚠️  pip 安装失败，试试系统包："
    echo "     Debian/Ubuntu: sudo apt install python3-cryptography"
    echo "     macOS:         brew install cryptography"
    exit 1
  }
fi

echo
echo "[2/3] 提取凭据…"
if $PY "$DIR/extract.py" --write; then
  echo "  凭据已保存"
else
  echo "  ⚠️  自动提取失败，稍后手动运行：$PY $DIR/extract.py --write"
fi

echo
echo "[3/3] 自检…"
$PY "$DIR/croli_gateway.py" --list || true

cat <<EOF

=== 完成 ===

启动网关：
    $PY $DIR/croli_gateway.py

默认监听 127.0.0.1:18900。要让局域网访问：
    $PY $DIR/croli_gateway.py --host 0.0.0.0

接 New API / SillyTavern：
    类型     : OpenAI
    Base URL : http://<本机IP>:18900
    API Key  : 任意非空
    模型     : claude-opus-5.5, gpt-6.1-sol, gpt-5.6-luna, DeepSeek-V4.1-Flash

开机自启（Linux）：
    mkdir -p ~/.config/systemd/user
    cp $DIR/croli-gateway.service ~/.config/systemd/user/
    systemctl --user enable --now croli-gateway

EOF
