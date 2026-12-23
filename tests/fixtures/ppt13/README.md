# PPT13 固定 TTS 音频 fixtures（tests/fixtures/ppt13）

> 供 PPT13 同词三境 / 跨句合并预演验收使用的确定性 TTS 音频 + ASR 复核证据。
> 完整来源、ASR 原文、映射结论与复现方式见：`data/evidence/ai-qa/ppt13/fixtures/README.md`。

## 快速使用

- 机器可读清单：`manifest.json`（schema `ppt13-fixtures.v1`）
  - 顶层 `fixtures` 为对象，键：`s3_media` / `s5_reported` / `s7_direct` / `merged_dialogue` / `merged_dialogue_full`（`fixture_order` 给推荐顺序）。
  - 每个 fixture 含 `file`（相对本目录）、`expected_text`、`asr_transcript`、`duration_s`、`sha256`、`parts`（按对话顺序；每项 `{index,file,text,duration_s,source_clip,sha256,asr_text}`）、`segments`。
  - 路径一律相对本目录（如 `audio/s3_media.wav`、`audio/parts/s1.wav`）。
- 主夹具：`audio/s3_media.wav`（3.57s）、`audio/s5_reported.wav`（3.18s）、`audio/s7_direct.wav`（2.04s，第7句直接威胁，ASR“你等着我今天就杀了你”）、`audio/merged_dialogue.wav`（16.20s < 60s，四句：1→3→5→7）、`audio/merged_dialogue_full.wav`（28.17s，八句 1→8）。
- 逐句 clips：`audio/parts/s1..s8.wav`（16:04 批，全量对话组件）；`audio/parts_short/s1,s3,s5,s7.wav`（16:05 批，短对话组件，与 merged_dialogue 逐样本一致）。
- 原始音频（全部保留，不清理）：`_raw/BOX01/`、`_raw/EDGE-01/`。
- 可选设备侧样本：`audio/optional/edge_s3_media.wav`、`edge_s5_reported.wav`（EDGE-01/160442_001/002，辨认为第3/5句；非主夹具）。

## 校验 / 重建

```bash
.venv/bin/python tests/fixtures/ppt13/tools/build_fixtures.py --verify   # 只校验
.venv/bin/python tests/fixtures/ppt13/tools/build_fixtures.py            # 重建 manifest + 拷贝
```

红线：未改产品代码、未写生产、未清理数据；音频为 Lead 原始 wav 字节级拷贝（16k 单声道 PCM s16le），未转码未裁剪。
