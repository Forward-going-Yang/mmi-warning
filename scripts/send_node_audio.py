"""模拟采集节点：把开发机上的音频发给边缘处理器（零第三方依赖）。

只依赖 Python 标准库（wave / json / base64 / urllib / array），
适用于开发机直接跑，不需要装 numpy、soundfile、requests。

它会做三件事：
  1. 读 wav，自动规整成 16 kHz 单声道 16-bit（立体声会混单，采样率会线性重采样）
  2. 算 RMS 能量，低于门限就当作「节点未越限」不上传（模拟真实节点的阈值触发）
  3. POST 到边缘的 /v1/node/audio，打印边缘的关键词/声学事件识别结果

用法（在开发机仓库根目录执行）：
    python3 scripts/send_node_audio.py                      # 用下面 DEFAULT_AUDIO 指定的文件
    python3 scripts/send_node_audio.py --file 我的录音.wav   # 临时指定别的文件
    python3 scripts/send_node_audio.py --dry-run             # 只算能量和报文大小，不发
    python3 scripts/send_node_audio.py --edge http://192.168.1.164:8765

要改默认音频路径，直接改下面 DEFAULT_AUDIO 这一行。
"""
from __future__ import annotations

import argparse
import array
import base64
import io
import json
import math
import os
import socket
import sys
import time
import urllib.error
import urllib.request
import wave

# ============ 你只需要改这一行 ============
DEFAULT_AUDIO = "demo-inputs/audio/demo-anomaly.wav"
# =========================================

DEFAULT_EDGE = "http://192.168.1.164:8765"
TARGET_SR = 16000


def read_wav(path: str) -> tuple[array.array, int, int, int]:
    """读 wav，返回 (采样数组, 采样率, 通道数, 位深)。"""
    if not os.path.exists(path):
        raise SystemExit(_missing_audio_hint(path))
    try:
        with wave.open(path, 'rb') as wf:
            channels = wf.getnchannels()
            width = wf.getsampwidth()
            rate = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
    except wave.Error as exc:
        raise SystemExit(
            '无法解析该 wav：%s\n'
            '提示：只支持 PCM wav。若文件是 mp3/m4a，请先转成 wav：\n'
            '  ffmpeg -i 原文件 -ar 16000 -ac 1 -c:a pcm_s16le 输出.wav' % exc
        )
    if width != 2:
        raise SystemExit(
            '只支持 16-bit PCM，当前位深 %d 字节（%d bit）。\n'
            '转换命令：ffmpeg -i 原文件 -ar 16000 -ac 1 -c:a pcm_s16le 输出.wav' % (width, width * 8)
        )
    samples = array.array('h')
    samples.frombytes(frames)
    if sys.byteorder == 'big':
        samples.byteswap()
    return samples, rate, channels, width * 8


def _missing_audio_hint(path: str) -> str:
    """文件不存在时给出可直接照做的提示。"""
    return (
        '找不到音频文件：' + path + '\n'
        '\n可能原因与处理：\n'
        '  1. 路径写错：改脚本顶部 DEFAULT_AUDIO，或用 --file 指定\n'
        '  2. 开发机上还没有测试音频：从中心拷两段过来\n'
        '     scp xb@192.168.1.142:~/wscf/demo-inputs/audio/demo-*.wav demo-inputs/audio/\n'
        '  3. 自己录一段：手机录音后转 wav\n'
        '     ffmpeg -i 录音.m4a -ar 16000 -ac 1 -c:a pcm_s16le demo-inputs/audio/my.wav'
    )


def to_mono_16k(samples: array.array, rate: int, channels: int) -> array.array:
    """立体声混单 + 任意采样率线性重采样到 16 kHz。"""
    # 1) 混单
    if channels > 1:
        mono = array.array('h')
        for i in range(0, len(samples) - channels + 1, channels):
            total = 0
            for c in range(channels):
                total += samples[i + c]
            mono.append(int(total / channels))
        samples = mono
    # 2) 重采样
    if rate == TARGET_SR:
        return samples
    if rate <= 0 or len(samples) == 0:
        return samples
    ratio = TARGET_SR / float(rate)
    out_len = max(1, int(round(len(samples) * ratio)))
    out = array.array('h')
    last = len(samples) - 1
    for i in range(out_len):
        pos = i / ratio
        left = int(pos)
        frac = pos - left
        if left >= last:
            out.append(samples[last])
        else:
            val = samples[left] * (1.0 - frac) + samples[left + 1] * frac
            out.append(int(round(val)))
    return out


def rms_dbfs(samples: array.array) -> float:
    """算整体 RMS 能量（dBFS，满量程 = 32768）。"""
    if not len(samples):
        return -120.0
    total = 0.0
    for s in samples:
        total += float(s) * float(s)
    rms = math.sqrt(total / len(samples))
    if rms <= 0:
        return -120.0
    return 20.0 * math.log10(rms / 32768.0)


def to_wav_bytes(samples: array.array, rate: int = TARGET_SR) -> bytes:
    """打包成 16 kHz 单声道 16-bit PCM 的 wav 字节流。"""
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(samples.tobytes())
    return buf.getvalue()


def post_json(url: str, payload: dict, timeout_s: float) -> tuple[int, dict | None, str]:
    """发 POST，返回 (状态码, 解析后的 JSON 或 None, 原始文本)。"""
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            text = resp.read().decode('utf-8', 'replace')
            try:
                return resp.status, json.loads(text), text
            except json.JSONDecodeError:
                return resp.status, None, text
    except urllib.error.HTTPError as exc:
        text = exc.read().decode('utf-8', 'replace')
        try:
            return exc.code, json.loads(text), text
        except json.JSONDecodeError:
            return exc.code, None, text
    except (urllib.error.URLError, socket.timeout, TimeoutError) as exc:
        raise SystemExit(_connect_hint(url, exc))


def _connect_hint(url: str, exc: Exception) -> str:
    """连不上边缘时的排查建议。"""
    return (
        '连接边缘失败：%s\n'
        '目标：%s\n'
        '\n请依次排查：\n'
        '  1) 边缘服务是否启动   ssh uw \'systemctl status wscf-edge-ingest\'\n'
        '  2) 端口是否在听       ssh uw \'ss -lntp | grep 8765\'\n'
        '  3) 从本机能否连通     curl -s http://192.168.1.164:8765/health\n'
        '  4) 地址是否写对       --edge http://<边缘IP>:8765\n'
        '  5) 来源 IP 白名单     edge.yaml 的 ingest.allow_cidrs 需含开发机网段'
    ) % (exc, url)


def print_result(status: int, data: dict | None, text: str) -> int:
    """打印识别结果，返回退出码。"""
    if data is None:
        print('[FAIL] 返回不是 JSON，HTTP %d：%s' % (status, text[:300]))
        return 1
    if not data.get('ok'):
        err = data.get('error') or {}
        print('[FAIL] 边缘拒绝：HTTP %d  %s：%s' % (status, err.get('code'), err.get('message')))
        print('       常见原因：音频不是 16k 单声道（E_BAD_AUDIO）、字段缺失（E_INVALID_PAYLOAD）、来源 IP 不在白名单（403）')
        return 1
    d = data.get('data') or {}
    print('HTTP %d  accepted=%s  segments=%s  events=%s  reported=%s'
          % (status, d.get('accepted'), d.get('segments'), d.get('events'), d.get('reported')))
    if d.get('reporter_error'):
        print('  上报中心告警：%s' % d.get('reporter_error'))

    kws = d.get('kws') or []
    aed = d.get('aed') or []
    print('  关键词命中：%d 条' % len(kws))
    if kws:
        print('    %-10s %8s %10s' % ('词', '置信度', 'offset_ms'))
        for k in kws:
            print('    %-10s %8.3f %10d' % (k.get('word', ''), float(k.get('conf', 0)), int(k.get('offset_ms', 0))))
    print('  声学事件：%d 条' % len(aed))
    for a in aed:
        print('    %-14s %.3f' % (a.get('event', ''), float(a.get('conf', 0))))

    events = int(d.get('events') or 0)
    reported = int(d.get('reported') or 0)
    if d.get('need_extended'):
        print('  结论：首传命中，边缘请求续传（events/reported 为 0 是正常的，合并后才上报）')
    elif d.get('phase') == 'extended':
        print('  结论：续传已合并并上报（events=%d reported=%d）' % (events, reported))
    elif events == 0:
        print('  结论：边缘两路都没命中，只加密留档、未上报（属正常，不是故障）')
    elif reported == 0:
        print('  结论：边缘识别到事件但没能上报中心，去查中心服务与网络（events>0 而 reported=0）')
    else:
        print('  结论：已上报中心，去查线索：curl -s http://192.168.1.142:8080/v1/clues?limit=3')
    return 0 if status == 200 else 1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析命令行参数。"""
    ap = argparse.ArgumentParser(
        description='模拟采集节点：把音频发给边缘处理器做关键词/声学事件识别',
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument('--file', default=DEFAULT_AUDIO, help='音频路径（默认 %s）' % DEFAULT_AUDIO)
    ap.add_argument('--edge', default=DEFAULT_EDGE, help='边缘地址（默认 %s）' % DEFAULT_EDGE)
    ap.add_argument('--node', default='cell-07-bed-01', help='节点编号 node_id')
    ap.add_argument('--threshold-db', type=float, default=-45.0, help='节点能量门限（低于则不上传），默认 -45')
    ap.add_argument('--timeout', type=float, default=180.0, help='请求超时秒数，默认 180')
    ap.add_argument('--repeat', type=int, default=1, help='重复发送次数，默认 1')
    ap.add_argument('--dry-run', action='store_true', help='只算能量与报文大小，不发请求')
    ap.add_argument(
        '--two-stage', action='store_true',
        help='两级回传：先发 4 秒，边缘命中后按请求续传剩余音频（设计里的省带宽机制）',
    )
    ap.add_argument('--primary-s', type=float, default=4.0, help='首传秒数，默认 4')
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """入口。"""
    args = parse_args(argv)
    path = args.file
    print('音频:', path)

    samples, rate, channels, bits = read_wav(path)
    duration_ms = int(round(len(samples) / float(rate * channels) * 1000)) if rate else 0
    print('原始: %d Hz / %d 声道 / %d-bit / %d ms' % (rate, channels, bits, duration_ms))

    mono = to_mono_16k(samples, rate, channels)
    energy = rms_dbfs(mono)
    print('规整: 16000 Hz / 1 声道 / %d ms' % int(round(len(mono) / 16.0)))
    print('RMS 能量: %.2f dBFS（节点门限 %.2f dBFS）' % (energy, args.threshold_db))

    if energy < args.threshold_db:
        print('结论: 未越限，节点不上传（退出码 0）')
        return 0

    def build_payload(samples, phase='primary', request_id=''):
        """按阶段构造请求体；audio 只带本阶段要传的样本。"""
        b64 = base64.b64encode(to_wav_bytes(samples)).decode('ascii')
        item = {
            'node_id': args.node,
            'ts': int(time.time() * 1000),
            'energy_db': round(energy, 2),
            'sample_rate': TARGET_SR,
            'channels': 1,
            'audio_format': 'wav',
            'audio_b64': b64,
            'phase': phase,
            'meta': {'source': 'dev-node-sim', 'origin_file': os.path.basename(path)},
        }
        if request_id:
            item['request_id'] = request_id
        if args.two_stage:
            item['supports_continuation'] = True
        return item, len(b64)

    url = args.edge.rstrip('/') + '/v1/node/audio'
    total_bytes = len(to_wav_bytes(mono))

    if args.two_stage:
        primary_n = max(1, int(args.primary_s * TARGET_SR))
        primary = mono[:primary_n]
        rest = mono[primary_n:]
        payload, b64_len = build_payload(primary, 'primary')
        print('两级回传：首传 %.1f s（%.1f KB），剩余 %.1f s 待命中后续传'
              % (len(primary) / float(TARGET_SR), b64_len / 1024.0, len(rest) / float(TARGET_SR)))
        if args.dry_run:
            print('DRY-RUN: 未发送。目标 %s' % url)
            return 0
        print('[发送] 首传 POST %s（node=%s）' % (url, args.node))
        started = time.time()
        status, data, text = post_json(url, payload, args.timeout)
        print('[返回] 耗时 %.1f ms' % ((time.time() - started) * 1000))
        rc = print_result(status, data, text)
        info = (data or {}).get('data') or {}
        if info.get('need_extended') and rest:
            rid = str(info.get('request_id') or '')
            max_ext = float(info.get('max_extended_s') or 60.0)
            ext_n = min(len(rest), max(1, int(max_ext * TARGET_SR)))
            payload2, b64_len2 = build_payload(rest[:ext_n], 'extended', rid)
            print('命中，边缘请求续传：request_id=%s，续传 %.1f s（%.1f KB）'
                  % (rid, len(rest[:ext_n]) / float(TARGET_SR), b64_len2 / 1024.0))
            status, data, text = post_json(url, payload2, args.timeout)
            rc = max(rc, print_result(status, data, text))
            # 口径统一：都按音频 base64 字节比较（不含 JSON 外壳）
            whole_b64 = len(base64.b64encode(to_wav_bytes(mono)))
            sent_b64 = b64_len + b64_len2
            print('带宽对比（音频 base64）：两级 %.1f KB vs 整段直传 %.1f KB（省 %.1f%%）'
                  % (sent_b64 / 1024.0, whole_b64 / 1024.0,
                     max(0.0, 100.0 * (1 - sent_b64 / float(whole_b64 or 1)))))
            print('若声音在文件开头附近触发，省下的比例约为 1 - 首传秒数/总秒数')
        else:
            print('未命中或无需续传：本次只花了首传 %.1f s 的流量' % (len(primary) / float(TARGET_SR)))
        return rc

    payload, b64_len = build_payload(mono)
    print('报文: %.1f KB（其中音频 base64 %.1f KB）' % (len(json.dumps(payload)) / 1024.0, b64_len / 1024.0))

    if args.dry_run:
        print('DRY-RUN: 未发送。目标 %s' % url)
        return 0

    rc = 0
    for idx in range(max(1, args.repeat)):
        if args.repeat > 1:
            print('--- 第 %d/%d 次 ---' % (idx + 1, args.repeat))
            payload['ts'] = int(time.time() * 1000)
        print('[发送] POST %s（node=%s）' % (url, args.node))
        started = time.time()
        status, data, text = post_json(url, payload, args.timeout)
        print('[返回] 耗时 %.1f ms' % ((time.time() - started) * 1000))
        rc = max(rc, print_result(status, data, text))
        if idx + 1 < args.repeat:
            time.sleep(1.0)
    return rc


if __name__ == '__main__':
    sys.exit(main())
