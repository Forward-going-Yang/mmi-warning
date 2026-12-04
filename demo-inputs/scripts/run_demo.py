#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键剧本: 按 L3->L2->L1 顺序自动推入样例, 播放"主持人台词", 逐级展示
三级(仅统计) -> 二级(复核队列) -> 一级(声光+弹窗+视频联动) 出口。
默认文本推入(最稳), 加 --with-audio 才附加音频。

用法:
    python run_demo.py                 # 全剧本, 每条间隔 5s
    python run_demo.py --delay 4       # 自定义间隔
    python run_demo.py --scene L1      # 只演 L1 压轴三类
    python run_demo.py --dry-run       # 只打印不发送
"""
import argparse, pathlib, sys, time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "inject"))

import inject  # noqa: E402

# 剧本: (阶段说明, 类别, 主持人话术)
SCRIPT = [
    ("[阶段1 建立信任] 先演示“正常对话”不误报——仅进入统计，系统不弹窗不报警",
     "NORMAL", "正常对话 → 预期三级"),
    ("[阶段1] 再演示“噪声/广播/歌词”中的敏感词不触发——证明语境理解与抗干扰",
     "NOISE_BC", "噪声广播 → 预期三级"),
    ("[阶段2 复核队列] “黑话歧义”(开饭/老地方/上山)——演示模式仅留档三级，不推送",
     "SLANG", "黑话歧义 → 预期三级（仅留档）"),
    ("[阶段2] “情绪强化但无明确威胁词”——单次情绪仅留档三级；同节点 5 分钟内累计 5 次才升一级",
     "EMOTION", "情绪强化（单次）→ 预期三级"),
    ("[阶段2] “二级关键词”——别推我/我受不了了，录入留档但不推送",
     "KEYWORD_L2", "二级关键词 → 预期二级（留档不推送）"),
    ("[阶段3 立即推送] “关键词+声学事件同频”——喊救命+尖叫声交叉印证，触发一级，声光+弹窗+视频联动",
     "KW_AE", "关键词+声学 → 预期一级"),
    ("[阶段3] “明确伤人威胁”——立即推送值班室",
     "ASSAULT", "伤人威胁 → 预期一级"),
    ("[阶段3 压轴] “自杀倾向”——多智能体一致判高危，立即推送并联动视频，演示结束",
     "SUICIDE", "自杀倾向 → 预期一级"),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--delay", type=float, default=5, help="每条间隔秒")
    ap.add_argument("--scene", choices=["all", "L3", "L2", "L1"], default="all")
    ap.add_argument("--with-audio", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--target", default=None)
    args = ap.parse_args()

    cfg = inject.load_config()
    samples = inject.load_samples(cfg)
    level_of = {"NORMAL": "L3", "NOISE_BC": "L3", "SLANG": "L3", "EMOTION": "L3",
                "KEYWORD_L2": "L2", "KW_AE": "L1", "ASSAULT": "L1", "SUICIDE": "L1"}

    steps = [(n, c, d) for n, c, d in SCRIPT
             if args.scene == "all" or level_of[c] == args.scene]

    for n, cat, d in steps:
        print("\n" + "=" * 60)
        print(n)
        print("主持人话术：「" + d + "」")
        for s in [x for x in samples if x["category"] == cat]:
            meta = {"category": s["category"], "expected_level": s["expected_level"],
                    "speaker": s.get("speaker", ""), "emotion": s.get("emotion", ""),
                    "note": s.get("note", "")}
            aud = None
            if args.with_audio and s.get("audio_path"):
                ath = HERE.parent / s["audio_path"]
                if ath.exists():
                    aud = inject.audio_payload_from_file(ath)
            kind = "audio" if aud else "text"
            p = inject.build_payload(cfg, kind, text=s["text"], audio=aud, meta=meta)
            print("\n推入 %s: %s" % (s["id"], s["text"]))
            inject.send(cfg, p, target=args.target, dry_run=args.dry_run)
            time.sleep(args.delay)
    print("\n剧本结束。")


if __name__ == "__main__":
    main()
