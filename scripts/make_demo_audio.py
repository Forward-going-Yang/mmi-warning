"""生成演示用测试音频：TTS 合成中文语音 -> 16 kHz 单声道 WAV，可选叠加撞击声。

用于在没有感知节点硬件时，构造「有异常 / 无异常」两段对比素材。

用法（在中心执行，需要外网访问 TTS）：
    python scripts/make_demo_audio.py            # 生成默认两段
    python scripts/make_demo_audio.py --list     # 只列可用的中文音色

依赖：edge-tts、soundfile、scipy、numpy（均已在中心 venv 中）
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly

SR = 16000

# 两段演示素材：异常段含高危关键词，正常段为日常对话
CLIPS = [
    {
        'name': 'demo-anomaly.wav',
        'voice': 'zh-CN-XiaoxiaoNeural',
        'rate': '+10%',
        'text': '救命啊！别打了！快来人！求求你们别打了！',
        'impact': True,
        'note': '含关键词 救命/别打了/来人，并叠加撞击声',
    },
    {
        'name': 'demo-normal.wav',
        'voice': 'zh-CN-YunxiNeural',
        'rate': '+0%',
        'text': '今晚食堂吃什么？明天早上几点出操？',
        'impact': False,
        'note': '日常对话，无关键词无异常声',
    },
]


def synth_mp3(text: str, voice: str, rate: str, out_mp3: str) -> None:
    """调用 edge-tts 合成语音到 mp3。"""
    import edge_tts

    async def _run() -> None:
        communicate = edge_tts.Communicate(text, voice, rate=rate)
        await communicate.save(out_mp3)

    asyncio.run(_run())


def to_mono_16k(path_in: str) -> np.ndarray:
    """读音频并转成 16 kHz 单声道 float32。"""
    data, sr = sf.read(path_in, dtype='float32', always_2d=True)
    mono = data.mean(axis=1)
    if sr != SR:
        g = np.gcd(int(sr), SR)
        mono = resample_poly(mono, SR // g, int(sr) // g).astype(np.float32)
    return mono


def synth_impact(duration_s: float = 0.35) -> np.ndarray:
    """合成一次撞击声：低频衰减正弦 + 瞬态噪声，用于触发声学事件。"""
    n = int(SR * duration_s)
    t = np.arange(n) / SR
    env = np.exp(-t * 18.0)
    low = np.sin(2 * np.pi * 85.0 * t) * env
    noise = np.random.default_rng(7).normal(0, 1, n) * np.exp(-t * 45.0)
    sig = 0.75 * low + 0.45 * noise
    return (sig / (np.max(np.abs(sig)) + 1e-9)).astype(np.float32)


def build_clip(spec: dict, out_dir: Path) -> Path:
    """生成单个片段并返回路径。"""
    out_path = out_dir / spec['name']
    with tempfile.TemporaryDirectory() as td:
        mp3 = os.path.join(td, 'tts.mp3')
        synth_mp3(spec['text'], spec['voice'], spec['rate'], mp3)
        mono = to_mono_16k(mp3)

    # 前后各留 0.5 秒静音，避免触发窗口把首字切掉
    pad = np.zeros(int(SR * 0.5), dtype=np.float32)
    mono = np.concatenate([pad, mono, pad])

    if spec.get('impact'):
        # 撞击叠加在语音第 1.2 秒处，制造「喊叫 + 撞击」同频
        imp = synth_impact()
        pos = int(SR * 1.2)
        end = min(len(mono), pos + len(imp))
        mono[pos:end] = np.clip(mono[pos:end] + imp[:end - pos] * 0.9, -1.0, 1.0)

    peak = float(np.max(np.abs(mono))) or 1.0
    mono = (mono / peak * 0.85).astype(np.float32)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(out_path, mono, SR, subtype='PCM_16')
    return out_path


def list_voices() -> None:
    """打印可用的中文音色。"""
    import edge_tts

    voices = asyncio.run(edge_tts.list_voices())
    zh = sorted(v['ShortName'] for v in voices if v['Locale'].startswith('zh-CN'))
    print('可用中文音色：')
    for v in zh:
        print('  ', v)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--out', default='demo-inputs/audio', help='输出目录')
    ap.add_argument('--list', action='store_true', help='只列出可用中文音色')
    ap.add_argument('--force', action='store_true', help='已存在也重新生成')
    args = ap.parse_args()

    if args.list:
        list_voices()
        return 0

    out_dir = Path(args.out)
    rc = 0
    for spec in CLIPS:
        target = out_dir / spec['name']
        if target.exists() and not args.force:
            print(f'[SKIP] {target} 已存在（--force 可覆盖）')
            continue
        try:
            path = build_clip(spec, out_dir)
            info = sf.info(str(path))
            print(f'[OK]   {path}  {info.duration:.2f}s  {info.samplerate}Hz  {info.channels}ch')
            print(f'       {spec["note"]}')
        except Exception as exc:  # noqa: BLE001
            print(f'[FAIL] {spec["name"]}: {type(exc).__name__}: {exc}')
            if 'edge_tts' in str(exc) or 'aiohttp' in str(exc):
                print('       可能原因：外网不可达 / TTS 服务被拦截。')
                print('       处理：确认能访问 speech.platform.bing.com；或在有网机器生成后拷贝过来。')
            rc = 1
    return rc


if __name__ == '__main__':
    sys.exit(main())
