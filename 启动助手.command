#!/bin/bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

# Automatically clear macOS Gatekeeper quarantine attributes on extracted files
xattr -dr com.apple.quarantine "$DIR" 2>/dev/null || true
chmod +x "$DIR/wecom-bridge" "$DIR/停止助手.command" 2>/dev/null || true

echo "=================================================="
echo "  企业微信自动报名助手 (macOS 通用版)"
echo "=================================================="

# 1. Locate Python 3 (>= 3.10) across standard macOS paths (Finder .command may have minimal PATH)
find_python3() {
  local candidates=(
    "/opt/homebrew/bin/python3"
    "/usr/local/bin/python3"
    "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3"
    "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3"
    "/Library/Frameworks/Python.framework/Versions/3.11/bin/python3"
    "/Library/Frameworks/Python.framework/Versions/3.10/bin/python3"
    "/Library/Frameworks/Python.framework/Versions/Current/bin/python3"
    "$HOME/miniconda3/bin/python3"
    "$HOME/anaconda3/bin/python3"
    "$HOME/.pyenv/shims/python3"
  )
  if command -v python3 >/dev/null 2>&1; then
    candidates+=("$(command -v python3)")
  fi
  for py in "${candidates[@]}"; do
    if [ -x "$py" ]; then
      # Avoid triggering Xcode CLT popup on uninitialized /usr/bin/python3 stub
      if [ "$py" = "/usr/bin/python3" ] && ! xcode-select -p >/dev/null 2>&1; then
        continue
      fi
      if "$py" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
        echo "$py"
        return 0
      fi
    fi
  done
  return 1
}

PY="$(find_python3 || true)"
if [ -z "$PY" ]; then
  echo "❌ 未检测到 Python 3.10+。"
  echo "请先安装 Python 3（任选一种方式）："
  echo "  1) 打开 https://www.python.org/downloads/macos/ 下载官方安装包一键安装"
  echo "  2) 或在终端运行: brew install python"
  echo "安装完成后重新打开本脚本即可。"
  read -r -p "按回车键退出..." _
  exit 1
fi
echo "🐍 Python: $PY ($("$PY" --version 2>&1))"

# 2. Ensure wecom-bridge binary exists (auto-compile if cloned from source)
if [ ! -x "$DIR/wecom-bridge" ]; then
  if [ -f "$DIR/WeComBridge.swift" ] && command -v swiftc >/dev/null 2>&1 && xcode-select -p >/dev/null 2>&1; then
    echo "🔧 未检测到预编译 wecom-bridge，正在使用 swiftc 本地编译（约 3~5 秒）..."
    swiftc -O "$DIR/WeComBridge.swift" -o "$DIR/wecom-bridge"
    chmod +x "$DIR/wecom-bridge"
    echo "✅ 编译完成：$DIR/wecom-bridge"
  else
    echo "❌ 缺少 wecom-bridge 可执行文件，且本机未安装 Xcode Command Line Tools。"
    echo "请直接从 GitHub Releases 下载「Mac 通用一键版 .zip」（内置编译好的二进制），"
    echo "或在终端运行 xcode-select --install 后重新打开本脚本。"
    read -r -p "按回车键退出..." _
    exit 1
  fi
fi

# 3. Prevent duplicate launch
if lsof -iTCP:18080 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "⚠️  助手已经在运行中 (http://127.0.0.1:18080)。"
  echo "如需重启，请先双击「停止助手.command」，再重新打开本脚本。"
  read -r -p "按回车键退出..." _
  exit 0
fi

# 4. Initialize config.json from config.example.json on first run
if [ ! -f "$DIR/config.json" ]; then
  if [ ! -f "$DIR/config.example.json" ]; then
    echo "❌ 未找到 config.json 或 config.example.json。"
    read -r -p "按回车键退出..." _
    exit 1
  fi
  cp "$DIR/config.example.json" "$DIR/config.json"
  echo "📄 已首次自动生成配置文件：config.json"
fi

# 5. First-run interactive setup wizard (API Key / Target Group / Self Name)
SETUP_FLAGS="$("$PY" -c '
import json, os, sys
with open(sys.argv[1], encoding="utf-8") as f:
    cfg = json.load(f)
cls = cfg.get("classifier", {})
has_key = bool((cls.get("api_key") or "").strip() or os.environ.get("DASHSCOPE_API_KEY") or os.environ.get("OPENAI_API_KEY") or os.environ.get("GEMINI_API_KEY"))
rules = cfg.get("rules") or []
first_groups = (rules[0].get("target_groups") or []) if rules else []
needs_group = (not first_groups) or any("请填写" in str(g) for g in first_groups)
names = cfg.get("agent", {}).get("self_names", [])
needs_name = any("请填写" in str(n) for n in names)
print(f"{int(not has_key)} {int(needs_group)} {int(needs_name)}")
' "$DIR/config.json")"

read -r NEEDS_KEY NEEDS_GROUP NEEDS_NAME <<< "$SETUP_FLAGS"

if [ "$NEEDS_KEY" = "1" ] || [ "$NEEDS_GROUP" = "1" ] || [ "$NEEDS_NAME" = "1" ]; then
  echo ""
  echo "👋 首次使用引导设置（仅需配置 1 次，保存在本地 config.json）："
fi

if [ "$NEEDS_KEY" = "1" ]; then
  echo ""
  echo "🔑 第 1 步：填写阿里云百炼 API Key（直连国内，无需代理）"
  echo "   获取地址：https://bailian.console.aliyun.com/ （创建 API-KEY，通常以 sk- 开头）"
  read -r -p "请粘贴你的百炼 API Key 后按回车: " INPUT_KEY
  INPUT_KEY="$(echo "$INPUT_KEY" | xargs)"
  if [ -n "$INPUT_KEY" ]; then
    "$PY" -c '
import json, sys
path, key = sys.argv[1], sys.argv[2]
with open(path, encoding="utf-8") as f:
    cfg = json.load(f)
cfg.setdefault("classifier", {})["api_key"] = key
fb = cfg["classifier"].get("fallback_classifier")
if isinstance(fb, dict) and (fb.get("provider") or "").lower() == (cfg["classifier"].get("provider") or "").lower():
    fb["api_key"] = ""
with open(path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)
' "$DIR/config.json" "$INPUT_KEY"
    echo "✅ 已保存 API Key 到本地 config.json"
  fi
fi

if [ "$NEEDS_GROUP" = "1" ]; then
  echo ""
  echo "💬 第 2 步：填写要监控的企业微信群名称（必须与群顶部名称一字不差，严格防误发）"
  read -r -p "请输入目标群完整名称后按回车: " INPUT_GROUP
  INPUT_GROUP="$(echo "$INPUT_GROUP" | xargs)"
  if [ -n "$INPUT_GROUP" ]; then
    echo "   可选安全锁：如该群是大群（例如 100+ 人），可填最小人数防撞名小群，直接回车则不限人数"
    read -r -p "请输入最小群人数限制 [默认 0]: " INPUT_MIN_MEMBERS
    INPUT_MIN_MEMBERS="$(echo "$INPUT_MIN_MEMBERS" | xargs)"
    if ! [[ "$INPUT_MIN_MEMBERS" =~ ^[0-9]+$ ]]; then
      INPUT_MIN_MEMBERS="0"
    fi
    "$PY" -c '
import json, sys
path, grp, min_m = sys.argv[1], sys.argv[2], int(sys.argv[3])
with open(path, encoding="utf-8") as f:
    cfg = json.load(f)
if cfg.get("rules"):
    cfg["rules"][0]["target_groups"] = [grp]
    cfg["rules"][0]["min_member_count"] = min_m
with open(path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)
' "$DIR/config.json" "$INPUT_GROUP" "$INPUT_MIN_MEMBERS"
    echo "✅ 已保存目标群「$INPUT_GROUP」（最小人数校验: $INPUT_MIN_MEMBERS）"
  fi
fi

if [ "$NEEDS_NAME" = "1" ]; then
  echo ""
  echo "🙋 第 2 步：填写你在企业微信中的真实姓名（用于识别自己发的消息，避免回复自己）"
  read -r -p "请输入你的企业微信姓名后按回车: " MY_NAME
  MY_NAME="$(echo "$MY_NAME" | xargs)"
  if [ -n "$MY_NAME" ]; then
    "$PY" -c '
import json, sys
path, name = sys.argv[1], sys.argv[2]
with open(path, encoding="utf-8") as f:
    cfg = json.load(f)
cfg.setdefault("agent", {})["self_names"] = [name, "我"]
with open(path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)
' "$DIR/config.json" "$MY_NAME"
    echo "✅ 已保存你的姓名「$MY_NAME」"
  fi
fi

# 6. Validate config before starting
CFG_CHECK="$("$PY" -c '
import json, os, sys
with open(sys.argv[1], encoding="utf-8") as f:
    cfg = json.load(f)
cls = cfg.get("classifier", {})
provider = (cls.get("provider") or "bailian").lower()
has_key = bool((cls.get("api_key") or "").strip() or os.environ.get("DASHSCOPE_API_KEY") or os.environ.get("OPENAI_API_KEY") or os.environ.get("GEMINI_API_KEY"))
rules = [r for r in (cfg.get("rules") or []) if r.get("enabled", True)]
groups = [g for r in rules for g in (r.get("target_groups") or []) if g and "请填写" not in str(g)]
if provider != "regex" and not has_key:
    print("ERR:NO_KEY")
elif not groups:
    print("ERR:NO_GROUP")
else:
    model = cls.get("model", "")
    fb = (cls.get("fallback_classifier") or {}).get("model", "")
    print(f"OK|{groups[0]}|{model}|{fb}")
' "$DIR/config.json")"

if [ "$CFG_CHECK" = "ERR:NO_KEY" ]; then
  echo ""
  echo "❌ 尚未配置 API Key，无法启动语义判定。"
  echo "请编辑 $DIR/config.json 填入 classifier.api_key，或重新运行本脚本输入。"
  read -r -p "按回车键退出..." _
  exit 1
elif [ "$CFG_CHECK" = "ERR:NO_GROUP" ]; then
  echo ""
  echo "❌ 尚未配置目标监控群名称。"
  echo "请编辑 $DIR/config.json 修改 rules[0].target_groups，或重新运行本脚本输入。"
  read -r -p "按回车键退出..." _
  exit 1
fi

IFS='|' read -r _ TARGET_GROUP PRIMARY_MODEL BACKUP_MODEL <<< "$CFG_CHECK"

# 7. Check macOS Accessibility permission for Terminal
SNAP_JSON="$("$DIR/wecom-bridge" snapshot 2>/dev/null || echo '{}')"
TRUSTED="$(echo "$SNAP_JSON" | "$PY" -c 'import sys,json; d=json.load(sys.stdin); print(d.get("trusted", False))' 2>/dev/null || echo "False")"
if [ "$TRUSTED" != "True" ]; then
  echo ""
  echo "⚠️  当前「终端」尚未获得 macOS 辅助功能权限！"
  echo "即将为你打开「系统设置 → 隐私与安全性 → 辅助功能」："
  echo "  1) 找到并勾选「终端 (Terminal)」开关（如列表里没有，点左下角 + 号添加 /System/Applications/Utilities/终端.app）"
  echo "  2) 勾完后关闭本窗口，重新双击「启动助手.command」即可！"
  open "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility" || true
  read -r -p "按回车键退出..." _
  exit 1
fi

WECOM_OK="$(echo "$SNAP_JSON" | "$PY" -c 'import sys,json; d=json.load(sys.stdin); print(d.get("ok", False))' 2>/dev/null || echo "False")"
if [ "$WECOM_OK" != "True" ]; then
  echo "⚠️  提醒：当前未检测到企业微信主窗口（请先打开企业微信主窗口，放后台遮住或最小化均可，但不要锁屏）。"
else
  ACTIVE_CHAT="$(echo "$SNAP_JSON" | "$PY" -c 'import sys,json; d=json.load(sys.stdin); print((d.get("activeChat") or {}).get("title") or "未识别")' 2>/dev/null || echo "")"
  echo "✅ 企业微信连接正常（当前窗口: ${ACTIVE_CHAT:-已打开}）"
fi

# 8. Disable macOS App Nap so WeCom background connection stays responsive
defaults write NSGlobalDomain NSAppSleepDisabled -bool YES 2>/dev/null || true

echo ""
echo "✅ 辅助功能权限正常 | 已开启防休眠保护 (caffeinate)"
echo "🎯 监控目标群：${TARGET_GROUP}（精确全字匹配 + 群人数防错群校验）"
echo "🤖 语义判定引擎：${PRIMARY_MODEL}${BACKUP_MODEL:+（主） + ${BACKUP_MODEL}（热备）} | 国内百炼直连"
echo "🌐 状态面板：http://127.0.0.1:18080/api/status"
echo "💡 挂机提示：人离开时请插电不要锁屏/合盖（按 F1 调暗屏幕即可），把目标群置顶更稳更快"
echo "🛑 停止方式：在本窗口按 Ctrl+C，或双击「停止助手.command」"
echo "--------------------------------------------------"

exec caffeinate -dimsu "$PY" "$DIR/server.py" --config "$DIR/config.json"
