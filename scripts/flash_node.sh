#!/usr/bin/env bash
# XIAO ESP32S3 Sense 烧录脚本（开发机使用）
# 用法：bash scripts/flash_node.sh [串口]   例：bash scripts/flash_node.sh /dev/ttyACM0
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

ESPTOOL="PYTHONPATH=$ROOT/.tools/flash python3 -m esptool"
PORT="${1:-}"

if [ -z "$PORT" ]; then
  echo "未指定串口，自动探测..."
  PORT=$(PYTHONPATH="$ROOT/.tools/flash" python3 -c 'from serial.tools import list_ports;ps=[p.device for p in list_ports.comports()];print(ps[0] if ps else "")')
fi
if [ -z "$PORT" ]; then
  echo "未找到串口：板子插了吗？检查 ls /dev/ttyACM* /dev/ttyUSB*" >&2
  exit 2
fi
echo "使用串口: $PORT"

if [ ! -r "$PORT" ]; then
  echo "没有 $PORT 读权限。执行下面任一：" >&2
  echo "  sudo usermod -aG dialout \$USER   # 重新登录" >&2
  echo "  sudo chmod 666 $PORT" >&2
  exit 3
fi

echo "=== 芯片信息 ==="
eval "PYTHONPATH=$ROOT/.tools/flash python3 -m esptool --chip esp32s3 -p $PORT flash-id"

if [ -f build/xiao_esp32s3_sense.ino.merged.bin ]; then
  echo "=== 烧录 merged bin ==="
  PYTHONPATH="$ROOT/.tools/flash" python3 -m esptool --chip esp32s3 -p "$PORT" -b 921600 \
    write-flash 0x0 build/xiao_esp32s3_sense.ino.merged.bin
else
  CLI=""
  if [ -x "$ROOT/.tools/arduino-cli/arduino-cli" ]; then
    CLI="$ROOT/.tools/arduino-cli/arduino-cli"
  elif command -v arduino-cli >/dev/null 2>&1; then
    CLI="arduino-cli"
  fi
  if [ -n "$CLI" ]; then
    echo "=== 未找到 merged bin，改用 arduino-cli upload ==="
    export ARDUINO_DIRECTORIES_DATA="$ROOT/.tools/arduino15"
    "$CLI" upload -p "$PORT" --fqbn esp32:esp32:XIAO_ESP32S3 firmware/xiao_esp32s3_sense
  else
    echo "没有 build/xiao_esp32s3_sense.ino.merged.bin，也没找到 arduino-cli。" >&2
    echo "先编译：export ARDUINO_DIRECTORIES_DATA=$ROOT/.tools/arduino15" >&2
    echo "        .tools/arduino-cli/arduino-cli compile --fqbn esp32:esp32:XIAO_ESP32S3 --output-dir build firmware/xiao_esp32s3_sense" >&2
    exit 4
  fi
fi

echo "=== 串口监视（Ctrl+C 退出）==="
PYTHONPATH="$ROOT/.tools/flash" python3 -m serial.tools.miniterm "$PORT" 115200
