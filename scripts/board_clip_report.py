"""查看板子最近上传的录音：时长、电平、KWS/AED 命中；可导出最新一条为 wav。

用法（在边缘机，需能读缓存密钥）：
    set -a; . ~/.config/wscf/edge.env; set +a
    python3 scripts/board_clip_report.py -n 5 --export
"""

import argparse
import os
import re
import sys

import numpy as np
import soundfile as sf

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from edge.cache import Cache  # noqa: E402
from edge.config import load_config  # noqa: E402
from edge.main import _build_aed, _build_kws  # noqa: E402

LOG = os.path.join(ROOT, 'logs', 'edge-ingest.log')


def recent_requests(ip: str, limit: int):
    """按日志顺序关联「片段落盘」与「INGEST」，返回 [(ts, clip_ref, bytes)]。"""
    if not os.path.isfile(LOG):
        return []
    rows = []
    last_clip = None
    clip_re = re.compile(r'片段落盘: clip_ref=(\S+)')
    ing_re = re.compile(r'^(\S+ \S+).*INGEST .*ip=%s .*bytes=(\d+)' % re.escape(ip))
    for line in open(LOG, encoding='utf-8', errors='replace'):
        m = clip_re.search(line)
        if m:
            last_clip = m.group(1)
            continue
        m = ing_re.search(line)
        if m:
            rows.append((m.group(1), last_clip, int(m.group(2))))
            last_clip = None
    return rows[-limit:]


def main() -> int:
    """入口。"""
    ap = argparse.ArgumentParser(description='查看板子最近上传的录音')
    ap.add_argument('-n', '--limit', type=int, default=5)
    ap.add_argument('--ip', default='192.168.1.100')
    ap.add_argument('--export', action='store_true')
    args = ap.parse_args()

    reqs = recent_requests(args.ip, args.limit)
    if not reqs:
        print('日志里没有该节点的请求：%s' % args.ip)
        return 1

    cfg = load_config(os.path.join(ROOT, 'edge.yaml'))
    cache = Cache(cfg.cache.dir, retain_days=cfg.cache.retain_days, key_env=cfg.crypto.key_env)
    kws = _build_kws(cfg)
    kws.load()
    aed = _build_aed(cfg)
    aed.load()

    print('%-19s %7s %8s %6s %8s  %s' % ('时间', '时长', 'RMS', '大小', 'KWS', 'AED'))
    latest = None
    for ts, ref, size in reqs:
        if not ref:
            print('%-19s %7s %8s %6d  （未找到片段）' % (ts, '-', '-', size))
            continue
        try:
            samples, rate = cache.load_clip(ref)
        except Exception as exc:
            print('%-19s 解密失败: %s' % (ts, exc))
            continue
        dur = len(samples) / float(rate)
        rms = 20.0 * np.log10(max(float(np.sqrt(np.mean(samples.astype(np.float64) ** 2))), 1e-9))
        kw = [h.word for h in kws.process(samples)]
        ae = ['%s %.2f' % (h.event, h.conf) for h in aed.process(samples)]
        print('%-19s %6.2fs %7.1fdB %5dK %6s  %s' % (
            ts, dur, rms, size // 1024, ','.join(kw) or '-', ','.join(ae) or '-'))
        latest = (ref, samples, rate)

    if args.export and latest:
        out = '/tmp/board_latest.wav'
        sf.write(out, latest[1], latest[2], subtype='PCM_16')
        print('已导出:', out, '（', latest[0], '）')
    return 0


if __name__ == '__main__':
    sys.exit(main())
