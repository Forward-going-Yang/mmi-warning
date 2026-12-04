#!/usr/bin/env bash
# 编译 XIAO ESP32S3 Sense 固件（必须带 PSRAM 参数，否则 PSRAM 不可用）
# 用法：bash scripts/build_node.sh
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
export ARDUINO_DIRECTORIES_DATA="$ROOT/.tools/arduino15"
mkdir -p build
"$ROOT/.tools/arduino-cli/arduino-cli" compile \
  --fqbn esp32:esp32:XIAO_ESP32S3 \
  --build-property build.defines=-DBOARD_HAS_PSRAM \
  --build-property build.psram_type=opi \
  --output-dir build firmware/xiao_esp32s3_sense
echo
echo "产物：build/xiao_esp32s3_sense.ino.merged.bin"
ls -lh build/xiao_esp32s3_sense.ino.merged.bin