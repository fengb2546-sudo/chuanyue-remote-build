#!/bin/bash
# 用法: bash apply-branding.sh <大图标PNG> [小图标PNG] [RustDesk源码目录]
# 环境变量（由 GitHub Actions Secrets 或本机 shell 提供）:
#   CHUANYUE_SERVER_HOST   例如 remote.example.com
#   CHUANYUE_RELAY_SERVER  可选，默认留空（跟随 hbbs -r 动态下发）
#   CHUANYUE_API_SERVER    可选，默认 https://${CHUANYUE_SERVER_HOST}（传 NONE 可不内置 API）
#   CHUANYUE_LEGACY_HOSTS  可选，逗号分隔的历史域名/IP 列表
#   CHUANYUE_PUB_KEY       必填，服务端 Ed25519 公钥
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
ICON="${1:-$DIR/icon-chuanyue.png}"
SMALL="${2:-$DIR/icon-chuanyue-small.png}"
SRC="${3:-.}"

# 确保依赖可用（兼容 Ubuntu 24.04 PEP 668 与 Windows runner）
python3 -c "import PIL, numpy" 2>/dev/null || \
  python3 -m pip install --quiet --break-system-packages pillow numpy 2>/dev/null || \
  python3 -m pip install --quiet pillow numpy

ARGS=(--src "$SRC" --icon "$ICON")
if [ -f "$SMALL" ]; then
  ARGS+=(--icon-small "$SMALL")
fi

python3 "$DIR/tools/apply_branding.py" "${ARGS[@]}"
