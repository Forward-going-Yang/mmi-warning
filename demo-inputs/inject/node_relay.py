#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""真实节点(串口/USB)事件 -> 统一注入 payload。
Seeed XIAO nRF52840 Sense 通过 USB-CDC 串口打印阈值触发事件行, 本脚本读取后
转成标准 payload 送入同一 ingest url, 让"真实节点"与"模拟注入"共用一条入口。
阈值触发才上报、不识别, 与总体架构一致(识别留在边缘盒)。

事件行格式(每行一条):
    EVENT sound_energy 3200
    EVENT accel_shock 9.8
    EVENT button_press 1
    EVENT tamper 1
    TEXT 我不想活了
也支持直接读 stdin 或文本文件(便于先离线回放真实节点日志)。

依赖(接真实串口时才需): pip install pyserial
用法:
    python node_relay.py --port /dev/ttyACM0 --baud 115200       # 读串口
    python node_relay.py --file node_events.log                  # 回放日志
    cat node_events.log | python node_relay.py --stdin           # 管道
"""
import argparse, pathlib, sys, time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import inject  # noqa: E402


def parse_line(line, cfg):
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    parts = line.split()
    if parts[0] == "TEXT":
        payload = inject.build_payload(cfg, "text", text=" ".join(parts[1:]),
                                       meta={"category": "NODE_RELAY"})
    elif parts[0] == "EVENT" and len(parts) >= 3:
        ch, val = parts[1], parts[2]
        payload = inject.build_payload(cfg, "event",
                                       event={"channel": ch, "value": float(val),
                                              "threshold": ch},
                                       meta={"category": "NODE_RELAY", "channel": ch})
    else:
        return None
    return payload


def run(lines, cfg, dry_run):
    for line in lines:
        line = line.rstrip("\n")
        if not line.strip():
            continue
        p = parse_line(line, cfg)
        if p:
            inject.send(cfg, p, dry_run=dry_run)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", help="串口设备, 如 /dev/ttyACM0")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--file", help="离线回放日志文件")
    ap.add_argument("--stdin", action="store_true", help="从标准输入读")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = inject.load_config()
    if args.stdin or (not args.port and not args.file and sys.stdin.isatty() is False):
        run(sys.stdin, cfg, args.dry_run)
        return
    if args.file:
        with open(args.file, encoding="utf-8") as f:
            run(f, cfg, args.dry_run)
        return
    if args.port:
        try:
            import serial  # pyserial
        except ImportError:
            print("缺少 pyserial，请先执行: pip install pyserial")
            return
        ser = serial.Serial(args.port, args.baud, timeout=1)
        print("监听 %s @ %d ..." % (args.port, args.baud))
        while True:
            line = ser.readline().decode("utf-8", "ignore")
            if line.strip():
                run([line], cfg, args.dry_run)
        return
    ap.print_help()


if __name__ == "__main__":
    main()
