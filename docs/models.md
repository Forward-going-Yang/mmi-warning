# 语音链路模型清单与加载验证记录

> 远程主机：`xb@192.168.1.142`（判断流水线 + vLLM，Arch，RTX 5060 8GB）与 `wscf@192.168.1.156`（边缘 ASR/情绪/KWS/PANNs + PG/portal，Arch）
> Python 环境（xb）：`~/wscf/.venv`（Python 3.12.16，vLLM 0.34.0 + torch 2.14.0+cu130，sherpa-onnx 2.0.3，funasr 1.4.29，onnxruntime 1.32.0，FlagEmbedding，faiss-cpu）
> 模型根目录：`~/wscf/models/`（本次新增 5 个模型，合计约 6.8GB；`models/` 总计 12GB，含既有 qwen2.5-7b-awq）
> 验证脚本：`~/wscf/models/_validate/val_*.py`；下载日志：`~/wscf/dl_*.log`；验证日志：`~/wscf/val_*.log`
> **全程未使用 sudo，未安装任何系统包。**

---

## 1. 模型总览

| 模型 | 用途 | 最终可用来源 | 大小 | 远程路径 | 验证结论 | 许可注意 |
|---|---|---|---|---|---|---|
| **SenseVoiceSmall** | ASR（中/英/日/韩/粤），自带语种识别 + 情绪 + 事件标签 | ModelScope `iic/SenseVoiceSmall` | 897 MB（`model.pt` 893 MB） | `~/wscf/models/SenseVoiceSmall` | ✅ **PASS** 真实转写返回非空中文：`开饭时间早上9点至下午5点。`（加载 1.0s / 推理 0.2s，CPU） | Apache-2.0 |
| **emotion2vec+ base** | 声学情绪识别（9 类） | ModelScope `iic/emotion2vec_plus_base` | 1.1 GB（`model.pt` 1.1 GB） | `~/wscf/models/emotion2vec_plus_base` | ✅ **PASS** 输出 9 类完整分布，Top1 = `中立/neutral 1.000`（加载 0.5s / 推理 0.3s，CPU） | Apache-2.0 |
| **bge-m3** | 文本向量（dense 1024 维），多语检索 | ModelScope `BAAI/bge-m3` | 4.3 GB（pytorch 2.2 GB + onnx 2.2 GB） | `~/wscf/models/bge-m3` | ✅ **PASS** 两句话编码输出 `(2, 1024)` → **1024 维** | MIT |
| **sherpa-onnx KWS zipformer wenetspeech 3.3M** | 中文关键词 / 唤醒词（声母+韵母建模单元） | `ghproxy.net` → GitHub Release `kws-models`（USTC 镜像无此仓库） | 36 MB（25 个文件） | `~/wscf/models/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01` | ✅ **PASS** 模型文件齐全；`KeywordSpotter` 创建成功 0.27s；7 段测试音频流式解码无异常，其中 4 段共触发 8 次检测 | Apache-2.0 |
| **PANNs CNN14**（AudioSet 527 类，Apache-2.0） | 声学事件分类（尖叫/撞击/玻璃破碎/金属摩擦） | 官方 checkpoint 自导出 ONNX（`thelou1s/panns-inference` → torch 2.14 / opset 18） | **313 MB**（model.onnx 80 KB + model.onnx.data 313 MB） | `~/wscf/models/panns-cnn14-audioset` | ✅ **PASS** 真实玻璃破碎召回 **77.3%**（ESC-50 22 条）、误报 **0%**（178 条室内负样本）；4 s 片段 295 ms（4 线程） | Apache-2.0 |
| ~~sherpa-onnx CED base audio-tagging~~（**已弃用 2026-11-26**） | 声学事件分类（猫叫/狗叫/水声/口哨…） | `hf-mirror.com` → HF `k2-fsa/sherpa-onnx-ced-base-audio-tagging-2024-04-19` | 543 MB（fp32 328 MB + int8 84 MB） | `~/wscf/models/sherpa-onnx-ced-base-audio-tagging` | ✅ **PASS** 真实打标：`Cat 0.908` / `Meow 0.844` / `Pig 0.803` / `Bark 0.657` / `Whistling 0.822`；fp32 `sha256` 与 HF LFS 哈希**逐字节一致** | 模型卡 `license` 字段为空；sherpa-onnx 生态整体 Apache-2.0，上游 CED 代码许可商用前请复核 |

> 备选关系：任务书第 5 项“YAMNet 或 sherpa-onnx audio-tagging”最初取的是 **sherpa-onnx CED**；2026-11-26 实测召回仅 27–36%，已替换为 **PANNs CNN14**（见下方 3.5）。

---

## 2. 下载脚本片段（均为实测可用）

### 2.1 ModelScope 三个模型（CLI，最快 ~6–12 MB/s）

```bash
MS=~/wscf/.venv/bin/modelscope
$MS download --model iic/SenseVoiceSmall        --local_dir ~/wscf/models/SenseVoiceSmall
$MS download --model iic/emotion2vec_plus_base  --local_dir ~/wscf/models/emotion2vec_plus_base
$MS download --model BAAI/bge-m3                --local_dir ~/wscf/models/bge-m3
# 后台跑 + 日志（大文件务必 nohup，避免 ssh 断连）：
# setsid nohup bash -c '$MS download --model iic/SenseVoiceSmall --local_dir ... >> ~/wscf/dl_sensevoice.log 2>&1' </dev/null >/dev/null 2>&1 &
```

- `AI-ModelScope/bge-m3` **不存在（404）**，正确的是 `BAAI/bge-m3`。
- ModelScope CLI 自带 sha256 校验，日志末尾出现 `Snapshot ready at ...` 且退出码 0 即可信。

### 2.2 音频事件模型（HF 镜像 + `hf` CLI）

```bash
HF_ENDPOINT=https://hf-mirror.com HF_HUB_ENABLE_HF_TRANSFER=0 \
  ~/wscf/.venv/bin/hf download k2-fsa/sherpa-onnx-ced-base-audio-tagging-2024-04-19 \
  --local-dir ~/wscf/models/sherpa-onnx-ced-base-audio-tagging
```

⚠️ 该仓库 `model.onnx`（343 MB）走单连接会**中途卡死**（实测停在 134 MB 达 7 分钟），且 hf-mirror 会提示 egress 限额。卡住后用 2.4 的分片脚本补下，并用 HF API 的 LFS 哈希校验：

```bash
curl -s "https://hf-mirror.com/api/models/k2-fsa/sherpa-onnx-ced-base-audio-tagging-2024-04-19?blobs=true" \
  | python -c "import sys,json;[print(s['rfilename'],s['size'],(s.get('lfs') or {}).get('sha256')) for s in json.load(sys.stdin)['siblings'] if s['rfilename'].endswith('.onnx')]"
sha256sum ~/wscf/models/sherpa-onnx-ced-base-audio-tagging/model.onnx
# 实测：896bda7e4b9e0814e895be92fcd4312ae511bd570291b9f24707d214cf53f773  ✅ 一致
```

### 2.3 KWS（GitHub Release → ghproxy.net + 12 线程分片）

USTC `github-release` **没有 k2-fsa**（见 §6），GitHub 直连不可达；唯一通的是 `ghproxy.net`，但单连接仅 ~10 KB/s。用分片把 31 MB 拉到 ~130 KB/s：

```bash
U="https://ghproxy.net/https://github.com/k2-fsa/sherpa-onnx/releases/download/kws-models/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01.tar.bz2"
python ~/wscf/models/_dl/pdl2.py "$U" ~/wscf/models/_dl/kws-zh.tar.bz2 12
tar -xjf ~/wscf/models/_dl/kws-zh.tar.bz2 -C ~/wscf/models/
```

### 2.4 通用并行 Range 下载器（`~/wscf/models/_dl/pdl2.py`，解决一切限速/卡死）

```python
import urllib.request, os, sys, time, concurrent.futures as cf
U, OUT = sys.argv[1], sys.argv[2]
N = int(sys.argv[3]) if len(sys.argv) > 3 else 8
TMP = OUT + ".parts"

def total_size():
    req = urllib.request.Request(U, headers={"Range": "bytes=0-0", "User-Agent": "curl/8"})
    with urllib.request.urlopen(req, timeout=90) as r:
        cr = r.headers.get("Content-Range", "")
        return int(cr.split("/")[-1]) if "/" in cr else int(r.headers["Content-Length"])

def fetch(i, s, e, p):
    for _ in range(8):
        try:
            have = os.path.getsize(p) if os.path.exists(p) else 0
            st = s + have
            if st > e: return p
            req = urllib.request.Request(U, headers={"Range": "bytes=%d-%d" % (st, e), "User-Agent": "curl/8"})
            with urllib.request.urlopen(req, timeout=180) as r, open(p, "ab") as f:
                while True:
                    c = r.read(65536)
                    if not c: break
                    f.write(c)
            if os.path.getsize(p) == e - s + 1: return p
        except Exception as ex:
            print("chunk", i, "retry", repr(ex)[:100], flush=True); time.sleep(3)
    raise RuntimeError("chunk %d failed" % i)

n = total_size(); os.makedirs(TMP, exist_ok=True)
chunk = n // N + 1
jobs = [(i, i*chunk, min(i*chunk+chunk-1, n-1)) for i in range(N)]
jobs = [j for j in jobs if j[1] <= j[2]]
with cf.ThreadPoolExecutor(len(jobs)) as ex:
    for f in [ex.submit(fetch, i, s, e, os.path.join(TMP, "p%02d" % i)) for i, s, e in jobs]:
        f.result()
with open(OUT, "wb") as o:
    for i, s, e in jobs:
        with open(os.path.join(TMP, "p%02d" % i), "rb") as f: o.write(f.read())
print("OK" if os.path.getsize(OUT) == n else "SIZE_MISMATCH")
```

**下载后用 `tar -tjf` 校验 bz2 完整性**（实测 KWS 包 `tar integrity rc: 0`）。

---

## 3. 各模型加载 / 推理代码片段

### 3.1 SenseVoiceSmall（ASR）

```python
from funasr import AutoModel          # funasr 1.4.29 已内置 SenseVoice 支持
D = "/home/xb/wscf/models/SenseVoiceSmall"

model = AutoModel(model=D, device="cpu", disable_update=True,
                  trust_remote_code=True, remote_code=D + "/model.py")

res = model.generate(input="zh_16k.wav", cache={}, language="auto", use_itn=True,
                     batch_size_s=60, merge_vad=True, merge_length_s=15)
raw = res[0]["text"]
# '<|zh|><|NEUTRAL|><|Speech|><|withitn|>开饭时间早上9点至下午5点。'

import re
text = re.sub(r"<\|[^|]*\|>", "", raw).strip()   # 去掉语种/情绪/事件/ITN 标签
```

- 输入要求 **16 kHz 单声道**。本机无 ffmpeg，用 `soundfile`(libsndfile 1.2.2，原生支持 MP3) + `librosa` 转码：
  ```python
  import librosa, soundfile as sf
  y, sr = librosa.load("example/zh.mp3", sr=16000, mono=True)
  sf.write("zh_16k.wav", y, 16000)
  ```
- 日志里出现 `Loading remote code failed: .../model.py, No module named 'model'` 与 `ffmpeg is not installed` **属正常告警，不影响推理**。

### 3.2 emotion2vec+ base（情绪）

```python
from funasr import AutoModel
D = "/home/xb/wscf/models/emotion2vec_plus_base"

model = AutoModel(model=D, device="cpu", disable_update=True)
res = model.generate("zh_16k.wav", granularity="utterance", extract_embedding=False)
labels, scores = res[0]["labels"], res[0]["scores"]
# labels = ['生气/angry','厌恶/disgusted','恐惧/fearful','开心/happy','中立/neutral',
#           '其他/other','难过/sad','吃惊/surprised','<unk>']   # 共 9 类
# Top1: ('中立/neutral', 1.0)
```

- 加载时会有 `Warning, miss key in ckpt: modality_encoders.AUDIO.decoder.*` —— 预训练编码器未用到的解码器层，正常。
- `granularity="frame"` 可拿帧级情绪曲线；`extract_embedding=True` 可拿 embedding 做聚类。

### 3.3 bge-m3（文本向量）

```python
D = "/home/xb/wscf/models/bge-m3"

# A) FlagEmbedding（官方推荐用法）
from FlagEmbedding import BGEM3FlagModel
m = BGEM3FlagModel(D, use_fp16=False, device="cpu")
v = m.encode(["今天天气很好，适合出门散步。", "Speech recognition converts audio to text."],
             max_length=64, return_dense=True, return_sparse=False, return_colbert_vecs=False)["dense_vecs"]
print(v.shape)                       # (2, 1024)

# B) 纯 transformers 均值池化（本机 GPU 被 vLLM 占满时的实际验证路径）
import torch
from transformers import AutoTokenizer, AutoModel
tok = AutoTokenizer.from_pretrained(D)
mdl = AutoModel.from_pretrained(D, torch_dtype=torch.float32).eval()
b = tok(sents, padding=True, truncation=True, max_length=64, return_tensors="pt")
with torch.no_grad():
    h = mdl(**b).last_hidden_state
mask = b["attention_mask"].unsqueeze(-1).float()
v = (h * mask).sum(1) / mask.sum(1)   # (2, 1024)
```

> ⚠️ **本机实测坑**：`BGEM3FlagModel(..., device="cpu")` 在该版本仍尝试上 CUDA，而 vLLM 已占 5.99 GB / 7.58 GB → `CUDA out of memory`。生产环境二选一：① 显式 `CUDA_VISIBLE_DEVICES=""` 再实例化；② 用上面的 transformers 兜底；③ 停 vLLM 后再用 GPU。
> 磁盘优化：只用 PyTorch 可删 `bge-m3/onnx/`（省 ~2.2 GB）；只用 ONNX 可删 `pytorch_model.bin`。

### 3.4 sherpa-onnx KWS（关键词 / 唤醒词）

```python
import sherpa_onnx, soundfile as sf
base = "/home/xb/wscf/models/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01"
sfx  = "epoch-12-avg-2-chunk-16-left-64"          # 另有 epoch-99-avg-1，可换

kws = sherpa_onnx.KeywordSpotter(
    tokens=f"{base}/tokens.txt",
    encoder=f"{base}/encoder-{sfx}.onnx",          # 追求体积可换 .int8.onnx
    decoder=f"{base}/decoder-{sfx}.onnx",
    joiner=f"{base}/joiner-{sfx}.onnx",
    keywords_file=f"{base}/test_wavs/test_keywords.txt",   # 或 {base}/keywords.txt
    num_threads=2, provider="cpu",
    keywords_score=1.0, keywords_threshold=0.25, max_active_paths=4, num_trailing_blanks=1)

y, sr = sf.read(wav_path, dtype="float32")        # 16 kHz 单声道
s = kws.create_stream(); s.accept_waveform(sr, y); s.input_finished()
while kws.is_ready(s):
    kws.decode_stream(s)
    r = kws.get_result(s)
    if isinstance(r, str) and r.strip():
        print("检测到:", r.strip())
```

- 自定义唤醒词：编辑 `keywords.txt`，每行 `拼音音节(空格分隔) @中文显示`，如 `x iǎo ài t óng x ué @小爱同学`。
- ⚠️ sherpa-onnx 2.0.3 的 `KeywordSpotter` **不接受 `keywords=[...]` 列表参数**（只支持 `keywords_file`）；阈值调高（如 0.5）可减少误触发。
- 实测该版本 `get_result()` 返回的是模型解码文本，与 `keywords.txt` 的显示词不完全对应——若做严格唤醒词判定，建议在校验层再比对显示词。

### 3.5 声学事件：PANNs CNN14（当前在用）与 sherpa-onnx CED（已弃用）

> **2026-11-26 起现网使用 PANNs CNN14**：真实玻璃破碎召回 77.3%、误报 0%（ESC-50 22 正 + 178 负），
> 体积 313 MB，4 秒片段 295 ms（4 线程）。CED 只保留作历史记录，见本节末尾。
> 选型依据与对比数据见 [aed-evaluation.md](aed-evaluation.md)。

**PANNs CNN14 用法（边缘 `edge/aed.py` 内部实现，onnxruntime 直连）**

```python
import onnxruntime as ort
import numpy as np

# 模型目录：~/wscf/models/panns-cnn14-audioset/
#   model.onnx（计算图）+ model.onnx.data（权重，须同目录）
#   class_labels_indices.csv（527 类 display_name）
session = ort.InferenceSession("model.onnx", providers=["CPUExecutionProvider"])
inputs = {i.name: i for i in session.get_inputs()}
#
# ⚠️ 三个关键点（踩过坑）：
#  1. 输入是 32 kHz 原始波形（不是 16 kHz，也不是外部算好的 log-mel）
#     —— log-mel 前端已编进计算图，引擎内做 16k→32k 多相重采样
#  2. 每窗 0.96 s，右补零到 32k×0.96=30720 点
#  3. 输出 527 维经 sigmoid 后即各类概率；映射到四类见 edge/aed.py 的 CATEGORY_MAP
```

**sherpa-onnx CED（已弃用，仅存档）**

```python
import sherpa_onnx, soundfile as sf
D = "/home/xb/wscf/models/sherpa-onnx-ced-base-audio-tagging"

cfg = sherpa_onnx.AudioTaggingConfig(
    model=sherpa_onnx.AudioTaggingModelConfig(
        ced=f"{D}/model.onnx",          # CED 模型走 ced= 字段；体积优先可换 model.int8.onnx
        num_threads=2, provider="cpu"),
    labels=f"{D}/class_labels_indices.csv",   # AudioSet 521 类
    top_k=5)
tag = sherpa_onnx.AudioTagging(cfg)

y, sr = sf.read(wav_path, dtype="float32")
st = tag.create_stream()
st.accept_waveform(sr, y)                 # 注意：OfflineStream 没有 input_finished()
for e in tag.compute(st):
    print(e.name, round(float(e.prob), 3))   # Cat 0.908 / Animal 0.905 / ...
```

- ⚠️ 该版本必须用 `AudioTaggingModelConfig(ced=...)`；直接传 `OfflineZipformerAudioTaggingModelConfig` 会报 `incompatible constructor arguments`。

---

## 4. 验证输出证据（原始关键行）

**SenseVoiceSmall**
```
Loading ckpt: .../SenseVoiceSmall/model.pt, status: <All keys matched successfully>
LOAD_OK 1.0s
INFER 0.2s
RAW: [{'key': 'zh_16k', 'text': '<|zh|><|NEUTRAL|><|Speech|><|withitn|>开饭时间早上9点至下午5点。'}]
CLEAN: 开饭时间早上9点至下午5点。
PASS
```

**emotion2vec+ base**
```
LOAD_OK 0.5s
INFER 0.3s
TOP3: [('中立/neutral', 1.0), ('难过/sad', 0.0), ('开心/happy', 0.0)]
NUM_CLASSES: 9
PASS
```

**bge-m3**
```
LOAD_OK(FlagEmbedding) 4.4s
FlagEmbedding failed: OutOfMemoryError('CUDA out of memory. ... Process 824 has 5.99 GiB memory in use')
SHAPE: torch.Size([2, 1024]) DIM: 1024
PASS
```

**KWS**
```
FILES_PRESENT: True
    tokens.txt 0.0 MB
    encoder-epoch-12-avg-2-chunk-16-left-64.onnx 12.15 MB
    decoder-epoch-12-avg-2-chunk-16-left-64.onnx 0.68 MB
    joiner-epoch-12-avg-2-chunk-16-left-64.onnx 0.25 MB
CREATE_OK 0.27s
  0.wav 5.61s -> []
  3.wav 8.03s -> ['文森特卡索', '法国']
  4.wav 4.60s -> ['蒋友伯', '女儿']
TOTAL_HITS: 8
PASS
```
（`tar -tjf` 完整性校验：`tar integrity rc: 0` → `DONE`）

**~~CED audio-tagging（fp32）~~（历史记录，已弃用）**
```
USING_MODEL: model.onnx 343.4 MB
CREATE_OK 0.30s
  1.wav  10.00s -> [('Cat', 0.908), ('Animal', 0.905), ('Domestic animals, pets', 0.87)]
  10.wav  7.84s -> [('Trickle, dribble', 0.468), ('Water', 0.333), ('Stream', 0.239)]
  11.wav 11.48s -> [('Meow', 0.844), ('Cat', 0.77), ('Animal', 0.683)]
  12.wav  8.97s -> [('Animal', 0.706), ('Dog', 0.673), ('Bark', 0.657)]
  13.wav  9.07s -> [('Pig', 0.803), ('Animal', 0.613), ('Oink', 0.221)]
  2.wav  10.00s -> [('Whistling', 0.822), ('Music', 0.379), ('Piano', 0.208)]
TAGGED: 6
PASS
```
int8 版本同样 PASS（置信度略降，如 `Cat 0.913`），可作为默认部署档位。

---

## 5. 复查 / 复现命令

```bash
# 一次性复跑全部验证
cd ~/wscf/models/_validate
for s in val_sensevoice val_emotion2vec val_bgem3 val_kws val_audiotag; do
  echo "===== $s ====="; ~/wscf/.venv/bin/python $s.py 2>&1 | tail -12
done

# 只查文件齐不齐
du -sh ~/wscf/models/{SenseVoiceSmall,emotion2vec_plus_base,bge-m3,sherpa-onnx-kws-*,sherpa-onnx-ced-*}
```

---

## 6. 换源与故障处理手册（实测结论）

| 目标 | 实测结果 | 最终可用方案 |
|---|---|---|
| GitHub 直连 | ❌ `curl` 返回 000（不可达） | 走代理 |
| **USTC** `mirrors.ustc.edu.cn/github-release/` | ❌ 返回 **404**：该镜像**只收录有限仓库，不含 k2-fsa** | 不可用（任务书给出的这条路径失效） |
| TUNA / NJU / SJTUG / BFSU `github-release` | ❌ 均无 `k2-fsa` | 不可用 |
| **ghproxy.net** | ✅ 206 可用，但**单连接仅 ~10 KB/s**；12 并发分片 ≈ 130 KB/s | **KWS tar.bz2 最终来源**（31 MB 约 4 分钟） |
| ghfast.top / gh-proxy.com / hub.gitmirror.com / ghproxy.cc / gh.llkk.cc / ghp.ci | ❌ 403 或连接失败 | 不可用 |
| **hf-mirror.com** | ✅ 可用（`resolve` 请求 307 跳转），但限速约 0.6 MB/s，大文件会**卡死**（`model.onnx` 停在 134 MB/7 min），并提示 egress 限额 | **CED audio-tagging 最终来源**：`hf download` + 卡住后 8 路 Range 补下 |
| HuggingFace 直连 | ❌ 不可达 | — |
| **ModelScope** | ✅ 小文件/大模型均 6–12 MB/s，CLI 自带 sha256 | SenseVoice / emotion2vec / bge-m3 |
| ModelScope 命名空间探测 | `iic/*`、`BAAI/*` 有效；`AI-ModelScope/bge-m3` **404**；`csukuangfj/*`、`k2-fsa/*`（sherpa-onnx 模型）**404** | sherpa-onnx 模型别在 ModelScope 找 |
| HF 上找 sherpa-onnx 模型 | `k2-fsa/sherpa-onnx-ced-*-audio-tagging-*` ✅ 有完整 onnx；`csukuangfj/sherpa-onnx-kws-*` ❌ 不存在；`moeru-ai/...kws-...` 只有 wasm 演示产物 | KWS 只能回 GitHub Release |
| ModelScope 搜索 API | ⚠️ 1.40.3 的 `HubApi.list_models({...})` 对任意关键词均返回空列表（接口形态已变），不能用来判定“模型不存在” | 改用**直接探测** `curl -o /dev/null -w "%{http_code}" .../api/v1/models/<id>` |
| HF 搜索 API | ✅ `https://hf-mirror.com/api/models?search=<kw>&author=<org>` 正常返回 | 找模型 ID 的首选 |

**通用排障顺序**
1. **404** → 先怀疑命名空间/仓库名，而不是网络。用 API 直接探测：`curl -s -o /dev/null -w "%{http_code}" https://www.modelscope.cn/api/v1/models/<id>`（ModelScope）/ `.../api/models/<org>/<name>`（HF 镜像）。
2. **403 / 限速** → 加 Range 分片并发（§2.4），或换 ghproxy.net；不要反复重试单连接。
3. **下载卡住** → 看 `<file>.incomplete` 的 mtime/size 是否还在变；不变就按 PID 杀掉，用 §2.4 换成 `OUT.parts` 分片重下。
4. **完整性** → tar 包用 `tar -tjf`；HF 文件用 LFS `sha256` 对照；ModelScope 看 `Snapshot ready` + 退出码。
5. **模型能下不能跑** → 优先怀疑 API 版本差异（见 §7），而不是权重损坏。

---

## 7. 本机环境坑位备忘

1. **禁止 sudo**：远程 sudo 需密码，免密已撤销。全程只用 `~/wscf/.venv`，未 `pacman` 装任何包。
2. **禁止 `pkill -f` / `pgrep -f`**：匹配串会命中当前 ssh 命令行自身，直接杀掉会话。杀进程请：按已知 PID，或 `ps -eo pid,comm,args` 精确过滤 `comm` 后再 `kill`。
3. **没有 ffmpeg**（`which ffmpeg` 为空）→ 音频处理用 `soundfile`（libsndfile 1.2.2 原生支持 MP3）+ `librosa`/`torchaudio` 转 16 kHz 单声道。
4. **GPU 被 vLLM 占满**：`systemd vllm` 常驻 127.0.0.1:8000，占 5.99 GB / 7.58 GB。任何 torch 模型默认上 CUDA 都会 OOM → 统一 `device="cpu"`（31 GB 内存，CPU 推理 ASR/embedding 完全够用）。
5. **sherpa-onnx 2.0.3 API 差异**（官方文档多为 1.10/1.11 写法）：
   - `AudioTagging` 用 `AudioTaggingModelConfig(ced=<path>)`；`AudioTaggingConfig(model=..., labels=..., top_k=...)`。
   - `OfflineStream` **没有 `input_finished()`**（那是 `OnlineStream` 的），直接 `tag.compute(stream)`。
   - `KeywordSpotter` **没有 `keywords=[...]`**，只有 `keywords_file=`。
   - `KeywordSpotter.get_result()` 返回 `str`，空串表示未命中。
6. **funasr 告警可忽略**：`Loading remote code failed ... No module named 'model'`（`remote_code` 指向单文件目录的导入问题）、`ffmpeg is not installed`。
7. **单次 ssh 命令别超 9 分钟**；大下载一律 `setsid nohup ... </dev/null >/dev/null 2>&1 &` 后轮询日志。

---

## 8. 交付状态

- 5 / 5 模型全部下载完成并逐项做了“真实加载 + 推理”验证，无失败项。
- 磁盘占用：`~/wscf/models/` 合计 12 GB（新增 5 个模型约 6.8 GB）。
- 所有下载源、卡点、替代方案已记录于 §2、§6；验证证据见 §4。
## 9. 模型作用与可替代性评估（2026-11-28）

### 9.1 判断机 xb（192.168.1.142，20 线程 / 31 GB / RTX 5060 8 GB）

| 模型 | 体积 | 跑在哪 | 作用 | 可否替代 | 结论 |
|---|---|---|---|---|---|
| **Qwen2.5-7B-Instruct-AWQ** | 5.2 GB | GPU（vLLM，6.2/8 GB） | 语义研判：三员投票（per_utterance 回滚路径）、上下文双模型委员会、黑话注释 | 难替代：规则覆盖不了语境 | **保留**；实测 8 GB 上最优（Qwen3-4B 更差、Qwen3-8B 放不下） |
| **SenseVoiceSmall** | 897 MB | CPU（.156 边缘） | 整句转写（16 kHz 中文 + 情绪标签） | 可替代 | **保留**：32× 实时最省算力；粤语 6.38% CER 可用 |
| **emotion2vec+ base** | 1.1 GB | CPU | 旧情绪证据（**默认停用**；.156 边缘改用个人基线偏离） | **可删** | 不参与定级，建议移出启动链路 |
| **bge-m3** | 4.3 GB | CPU | 黑话/相似线索向量检索 | 可替代 | 保留；若延迟敏感可换 bge-small-zh（约 100 MB，需复测黑话召回） |

#### 语义模型候选（已实测，同一 25 条评测集）

| 模型 | 纯语义准确率 | 召回 | 显存 | 结论 |
|---|---|---|---|---|
| **Qwen2.5-7B-AWQ** | **0.720** | **0.538** | 6.2 GB | ✅ 当前最优 |
| Qwen3-4B-AWQ | 0.640 | 0.385 | 4.5 GB | 更差，不换 |
| Qwen3-4B（思考模式） | 0.560 | 0.231 | 4.5 GB | 更差且慢 8× |
| Qwen3-8B-AWQ | — | — | 需 >12 GB | 8 GB 放不下（KV 仅 0.06 GiB） |

#### ASR 候选（来自 `docs/dialect-eval-report.md`，真实方言测试集）

| 模型 | 粤语 CER | 河南 CER | RTF | 结论 |
|---|---|---|---|---|
| **SenseVoice-Small** | 6.38% | 17.0% | 0.031（32× 实时） | ✅ 默认首选 |
| Qwen3-ASR-0.6B | **4.26%** | 13.5% | 0.34（2.9× 实时） | 粤语更准但慢 10 倍；可做**粤语路由** |
| Paraformer-large 多方言 | 18.09% | 10.81% | 0.032 | 粤语差，不换 |
| FireRedASR2 / Dolphin-small / Fun-ASR-Nano | — | — | — | 本机有模型，未纳入主表 |

> 建议：默认 SenseVoice；若监室以粤语为主，按房间配置路由到 Qwen3-ASR-0.6B（慢但准）。

### 9.2 边缘 wscf-node（192.168.1.156，20 线程 / 31 GB）

| 模型 | 体积 | 作用 | 可否替代 | 结论 |
|---|---|---|---|---|
| **sherpa-onnx KWS zipformer 3.3M** | 36 MB | 流式关键词识别（248 条词表） | 可替代（更大的 KWS 模型召回更高、CPU 更贵） | **保留**：3.3M 是 CPU 性价比最优；提升靠 DSP + 词表，不靠换大模型 |
| **PANNs CNN14 AED** | 313 MB | 声学事件（玻璃/尖叫/撞击/金属） | 可替代 | **保留**：CED 已证明更差（玻璃召回 27–36%）；YAMNet 更省但更弱 |
| **SenseVoiceSmall** | 897 MB | 实时转写，事件带 `text` | 可替代 | **保留**（随边缘迁移到 .156） |
| **情绪基线偏离**（`edge/emotion.py`） | 无额外权重 | 个人基线偏离，事件带 `emotion` | 可替代 | **保留**（复用 `app/emotion_baseline.py`） |
| ~~CED~~ | 543 MB | 已弃用 | — | **可删**（边缘与中心各一份，共 1.1 GB） |

### 9.3 一句话结论

| 层 | 不可替代的 | 有更优选项的 | 可删的 |
|---|---|---|---|
| 判断机 .142 | 语义 LLM（规则替代不了语境）、bge-m3 | bge-m3 可降级 | CED |
| 边缘 .156 | KWS + AED + ASR + 情绪基线（实时性要求） | KWS 可换更大模型、AED 可换 BEATs（更准更重） | emotion2vec、CED |

### 9.4 下一步建议（按性价比）

| # | 动作 | 收益 | 成本 |
|---|---|---|---|
| 1 | 删 emotion2vec 与 CED（两机共约 2.2 GB） | 省内存/CPU，启动更快 | 低 |
| 2 | 粤语房间路由到 Qwen3-ASR-0.6B | 粤语 CER 6.38%→4.26% | 低（已有模型） |
| 3 | bge-m3 换 bge-small-zh 复测 | 检索延迟下降 | 中（需复测召回） |
| 4 | 升级 12 GB 显卡后试 Qwen3-8B | 语义上限提升 | 高（硬件） |
| 5 | 边缘 KWS 换更大模型 | 召回提升 | 中（CPU 占用上升） |
