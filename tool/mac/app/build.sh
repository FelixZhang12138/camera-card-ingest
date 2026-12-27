#!/bin/bash
# 打包 选片台.app。用法：build.sh [输出文件夹]（默认 /Applications）。改了 tool/cull 里的代码要重新打包。
set -euo pipefail
cd "$(dirname "$0")"
OUT="${1:-/Applications}/选片台.app"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/xpt.XXXXXX")"; trap 'rm -rf "$TMP"' EXIT
A="$TMP/选片台.app/Contents"
mkdir -p "$A/MacOS" "$A/Resources/cull"
cp ../../cull/{cull,backup,drafts}.py ../../cull/{home,review,drafts}.html ../../cull/develop.swift "$A/Resources/cull/"
swiftc -O -o "$A/MacOS/xuanpiantai" main.swift
"$HOME/Library/Application Support/选片台/venv/bin/python" icon.py "$TMP/icon.iconset"
iconutil -c icns "$TMP/icon.iconset" -o "$A/Resources/icon.icns"
cat > "$A/Info.plist" <<'P'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleExecutable</key><string>xuanpiantai</string>
<key>CFBundleIdentifier</key><string>local.xuanpiantai</string>
<key>CFBundleName</key><string>选片台</string>
<key>CFBundleDisplayName</key><string>选片台</string>
<key>CFBundleIconFile</key><string>icon</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleShortVersionString</key><string>1.0</string>
<key>CFBundleVersion</key><string>1</string>
<key>NSHighResolutionCapable</key><true/>
<key>NSRemovableVolumesUsageDescription</key><string>读取存储卡上的照片，并备份到备份盘。</string>
<key>NSAppTransportSecurity</key><dict><key>NSAllowsLocalNetworking</key><true/></dict>
</dict></plist>
P
codesign --force -s - "$TMP/选片台.app"
if [ -e "$OUT" ] && [ "$(defaults read "$OUT/Contents/Info" CFBundleIdentifier 2>/dev/null)" != local.xuanpiantai ]; then
  echo "$OUT 已经有一个别的应用，没有覆盖。"; exit 1
fi
rm -rf "$OUT"; ditto "$TMP/选片台.app" "$OUT"
echo "好了：$OUT"
