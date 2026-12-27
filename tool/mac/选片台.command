#!/bin/bash
# 选片台（Mac）：双击运行。
# 第一次会在 ~/Library/Application Support/选片台/venv 建 Python 环境并装 Pillow、numpy（要联网，约 1 分钟）。
# 选片记录写在 ~/Pictures/选片台/状态/，不写 SD 卡；归档盘只在点「备份初筛」时新增文件。
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
cd "$(dirname "$0")/.." || exit 1
TOOL="$(pwd)"
VENV="$HOME/Library/Application Support/选片台/venv"
if [ ! -x "$VENV/bin/python" ]; then
  echo "第一次运行：准备 Python 环境（Pillow + numpy）…"
  mkdir -p "$(dirname "$VENV")"
  if ! python3 -m venv "$VENV" || ! "$VENV/bin/python" -m pip install -q --upgrade pip pillow numpy; then
    rm -rf "$VENV"
    echo "安装失败：检查网络后再双击一次。"; read -n1 -r -p "按任意键关闭窗口"; exit 1
  fi
fi
command -v ffmpeg >/dev/null || echo "提示：没装 ffmpeg，视频扫描用不了。在终端运行：brew install ffmpeg"
"$VENV/bin/python" "$TOOL/cull/cull.py" menu
echo
read -n1 -r -p "按任意键关闭窗口"
