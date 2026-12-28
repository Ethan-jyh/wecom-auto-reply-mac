#!/bin/bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"

PIDS="$(pgrep -f "server\.py --config .*config\.json" || true)"
if [ -z "$PIDS" ]; then
  PIDS="$(lsof -tiTCP:18080 -sTCP:LISTEN 2>/dev/null || true)"
fi

BRIDGE_PIDS="$(pgrep -f "$DIR/wecom-bridge daemon" || true)"

if [ -z "$PIDS" ] && [ -z "$BRIDGE_PIDS" ]; then
  echo "ℹ️  当前没有正在运行的企业微信自动报名助手。"
  exit 0
fi

if [ -n "$PIDS" ]; then
  echo "正在停止助手进程 (PID: $PIDS)..."
  kill $PIDS 2>/dev/null || true
fi
if [ -n "$BRIDGE_PIDS" ]; then
  kill $BRIDGE_PIDS 2>/dev/null || true
fi

sleep 1

LEFT="$(lsof -tiTCP:18080 -sTCP:LISTEN 2>/dev/null || true)"
if [ -n "$LEFT" ]; then
  kill -9 $LEFT 2>/dev/null || true
fi

echo "✅ 已彻底停止企业微信自动报名助手。"
