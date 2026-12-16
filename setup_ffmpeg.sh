#!/usr/bin/env bash
# 下载 imageio-ffmpeg 提供的 ffmpeg 可执行文件到 bin/ffmpeg。
# 仓库里不直接提交这个二进制文件；没有 ffmpeg 时运行本脚本即可。
set -euo pipefail

BASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="$BASE_DIR/bin/ffmpeg"
PYTHON="${PYTHON:-python3}"
VERSION="${IMAGEIO_FFMPEG_VERSION:-0.8.2}"

if [[ -x "$DEST" && "${FORCE:-0}" != "1" ]]; then
  echo "ffmpeg 已存在：$DEST"
  "$DEST" -version | sed -n '1p'
  exit 0
fi

if ! command -v "$PYTHON" >/dev/null 2>&1; then
  echo "找不到 python3。请手动安装 ffmpeg，并把 config.json 的 ffmpeg_path 指向它。" >&2
  exit 1
fi

if ! "$PYTHON" -m pip --version >/dev/null 2>&1; then
  echo "当前 python3 没有 pip，无法自动下载 ffmpeg。" >&2
  echo "请手动安装 ffmpeg，并把 config.json 的 ffmpeg_path 指向它。" >&2
  exit 1
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

echo "正在从 PyPI 下载 imageio-ffmpeg==${VERSION} ..."
"$PYTHON" -m pip download --quiet --only-binary=:all: --no-deps \
  -d "$TMP_DIR" "imageio-ffmpeg==${VERSION}"

WHEEL="$(find "$TMP_DIR" -maxdepth 1 -name 'imageio_ffmpeg-*.whl' -print | sed -n '1p')"
if [[ -z "$WHEEL" ]]; then
  echo "没有下载到 wheel 文件。" >&2
  exit 1
fi

mkdir -p "$TMP_DIR/extract"
"$PYTHON" - "$WHEEL" "$TMP_DIR/extract" <<'PY'
import sys
import zipfile

wheel, out = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(wheel) as zf:
    for name in zf.namelist():
        if name.startswith("imageio_ffmpeg/binaries/ffmpeg-") and not name.endswith("/"):
            zf.extract(name, out)
PY

BIN="$(find "$TMP_DIR/extract/imageio_ffmpeg/binaries" -maxdepth 1 -type f -name 'ffmpeg-*' -print | sed -n '1p')"
if [[ -z "$BIN" ]]; then
  echo "下载的包里没有找到 ffmpeg 可执行文件。" >&2
  exit 1
fi

mkdir -p "$BASE_DIR/bin"
cp "$BIN" "$DEST"
chmod 755 "$DEST"

if ! "$DEST" -version >/dev/null 2>&1; then
  echo "下载的 ffmpeg 无法运行，可能与当前系统架构不匹配。" >&2
  exit 1
fi

echo "已安装：$DEST"
"$DEST" -version | sed -n '1p'
