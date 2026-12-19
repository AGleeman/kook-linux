#!/usr/bin/env bash
# 把当前仓库里的屏幕分享补丁安装到系统已安装的 KOOK（默认 /opt/KOOK/resources/app）。
# 需要管理员权限：sudo bash scripts/apply-installed.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEST="${KOOK_APP_DIR:-/opt/KOOK/resources/app}"

if [ ! -d "$DEST/src/media" ]; then
  echo "找不到已安装的 KOOK 目录：$DEST（可用 KOOK_APP_DIR=... 指定）" >&2
  exit 1
fi
if [ ! -w "$DEST" ] && [ "$(id -u)" -ne 0 ]; then
  echo "需要管理员权限写入 $DEST，请用 sudo 运行本脚本。" >&2
  exit 1
fi

STAMP="$(date +%Y%m%d-%H%M%S)"
for rel in main.js preload-shim.js src/media/kwin-windows.py src/media/pw-audio.py; do
  if [ -f "$DEST/$rel" ] && [ ! -f "$DEST/$rel.bak-$STAMP" ]; then
    cp -a "$DEST/$rel" "$DEST/$rel.bak-$STAMP"
  fi
done

install -m 0644 "$ROOT/patches/main.js" "$DEST/main.js"
install -m 0644 "$ROOT/patches/preload-shim.js" "$DEST/preload-shim.js"
install -m 0755 "$ROOT/patches/src/media/kwin-windows.py" "$DEST/src/media/kwin-windows.py"
install -m 0755 "$ROOT/patches/src/media/pw-audio.py" "$DEST/src/media/pw-audio.py"
install -m 0755 "$ROOT/patches/src/media/portal-screencast.py" "$DEST/src/media/portal-screencast.py"
install -m 0755 "$ROOT/patches/src/media/win-geom.py" "$DEST/src/media/win-geom.py"

echo "已安装补丁到 $DEST（备份后缀 .bak-$STAMP）"
echo "请完全退出并重新启动 KOOK 使修改生效。"
