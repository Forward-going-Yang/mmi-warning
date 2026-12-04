# 部署与运行

状态：已定稿 | 版本：1.0 | 更新：2026-11-25 | 责任人：实施组

相关文档：[tech-stack.md](tech-stack.md) · [api-contract.md](api-contract.md)

## 1. 硬件与网络

| 角色 | 设备 | 数量 | 网络 |
|---|---|---|---|
| 中心 | RTX 5060 8GB / 内存 ≥32GB / Ubuntu 24.04 | 1 | 内网固定 IP |
| 边缘 | UN-LAB-HS12G（i5 / 16GB / 1TB / Ubuntu） | 1 | 内网固定 IP，可访问中心 |
| 节点 | Seeed XIAO nRF52840 Sense | 1 - 3 | BLE 或 USB 串口接边缘 |
| 输入 | USB 麦克风 | 1 | 接边缘或中心 |

中心与边缘之间只需单向可达（边缘 -> 中心 TCP 8000）。全环境不接入互联网。

## 2. 环境准备

### 2.1 中心

中心实际环境为 Arch Linux，系统 Python 为 3.14（vLLM 不支持），使用独立发行版 Python 3.12。

```bash
# 1. 驱动确认（驱动 >= 580，支持 Blackwell / sm_120）
nvidia-smi    # 应显示 RTX 5060，compute_cap 12.0

# 2. 基础依赖
sudo pacman -S --needed git base-devel ffmpeg libsndfile

# 3. Python 3.12 独立发行版（GitHub 不可达时走 USTC github-release 镜像）
MIR=https://mirrors.ustc.edu.cn/github-release
mkdir -p ~/.local/bin ~/.local/share/python312
curl -sSL -o /tmp/py312.tar.gz \
  "$MIR/astral-sh/python-build-standalone/20261124/cpython-3.12.16%2B20261124-x86_64-unknown-linux-gnu-install_only.tar.gz"
tar xzf /tmp/py312.tar.gz -C ~/.local/share/python312 --strip-components=1

# 4. venv 与依赖
~/.local/share/python312/bin/python3.12 -m venv ~/wscf/.venv
~/wscf/.venv/bin/pip install -U pip
~/wscf/.venv/bin/pip install vllm fastapi uvicorn streamlit langgraph langchain-openai \
    funasr FlagEmbedding faiss-cpu sherpa-onnx onnxruntime numpy soundfile
```

> Arch 系统 Python 标记了 PEP 668（externally-managed），且系统源无 python312（AUR 不可达）。因此不要尝试修复系统 pip，直接使用上面的独立发行版。

### 2.2 边缘

```bash
sudo apt update && sudo apt install -y python3.11 python3.11-venv ffmpeg libasound2-dev
python3.11 -m venv .venv && . .venv/bin/activate
pip install -U pip
pip install sherpa-onnx onnxruntime requests soundfile numpy
```

## 3. 模型与资产

所有模型预先离线下载，放在 `models/` 下，不以任何方式在线拉取。

| 资产 | 目标目录 | 说明 |
|---|---|---|
| Qwen2.5-7B-Instruct-AWQ | `models/qwen2.5-7b-instruct-awq/` | 约 4.5GB |
| SenseVoice-Small | `models/sensevoice-small/` | ASR |
| emotion2vec+ base | `models/emotion2vec-base/` | 情绪 |
| bge-m3 | `models/bge-m3/` | 向量 |
| sherpa-onnx KWS Zipformer 3.3M | `models/kws-zipformer/` | 中文关键词 |
| PANNs CNN14 | `models/panns-cnn14-audioset/` | 声学事件（model.onnx + model.onnx.data + 标签） |

```bash
# 示例：使用国内镜像预下载（仅在准备阶段联网执行一次）
export HF_ENDPOINT=https://hf-mirror.com
huggingface-cli download Qwen/Qwen2.5-7B-Instruct-AWQ --local-dir models/qwen2.5-7b-instruct-awq
```

## 4. 启动

### 4.1 中心

```bash
# 1) LLM 服务（生产用 systemd，见 §4.3）
vllm serve models/qwen2.5-7b-instruct-awq \
  --served-model-name qwen2.5-7b-instruct-awq \
  --host 127.0.0.1 --port 8000 \
  --max-model-len 2048 \
  --gpu-memory-utilization 0.95 \
  --max-num-seqs 1 \
  --no-enable-prefix-caching \
  --attention-backend TRITON_ATTN \
  --enforce-eager

# 参数约束（8GB 显存实测得出，勿改动，原因见 ADR-0001 §实测结论）
#   max-model-len 8192 或 gpu-memory-utilization 0.90 会因 KV cache 不足启动失败
#   --attention-backend TRITON_ATTN 不可省略：默认后端预留工作区后仅剩 0.11GiB 给 KV
#   --kv-cache-dtype fp8 会触发 FlashInfer JIT 编译，需要 nvcc，本机未装 CUDA toolkit

# 2) 业务服务
uvicorn app.main:app --host 0.0.0.0 --port 8080

# 3) 值班看板
streamlit run app/console.py --server.port 8501
```

### 4.3 中心服务常驻（systemd）

`/etc/systemd/system/vllm.service`：

```ini
[Unit]
Description=vLLM OpenAI-compatible server (Qwen2.5-7B-Instruct-AWQ)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=xb
Group=xb
WorkingDirectory=/home/xb/wscf
Environment=HOME=/home/xb
Environment=PATH=/home/xb/wscf/.venv/bin:/usr/local/bin:/usr/bin
ExecStart=/home/xb/wscf/.venv/bin/vllm serve /home/xb/wscf/models/qwen2.5-7b-instruct-awq --served-model-name qwen2.5-7b-instruct-awq --host 127.0.0.1 --port 8000 --max-model-len 2048 --gpu-memory-utilization 0.95 --max-num-seqs 1 --no-enable-prefix-caching --attention-backend TRITON_ATTN --enforce-eager
Restart=on-failure
RestartSec=10
TimeoutStartSec=300

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now vllm
systemctl status vllm          # 冷启动约 30s，热启动 10s
```

> 服务只监听 `127.0.0.1`。对外由 FastAPI 统一入口暴露，不直接开放 8000。

### 4.2 边缘

```bash
python -m edge.main --config edge.yaml
```

### 4.3 演示注入（可选）

```bash
# 指向中心入口
python demo-inputs/inject/inject.py --config demo-inputs/inject/config.json list
python demo-inputs/inject/inject.py text "我不想活了" --cat SUICIDE
python demo-inputs/scripts/run_demo.py --scene L1
```

## 5. 配置项

### 5.1 中心 `config/config.yaml`

由 `config.yaml.example` 复制而来，服务通过环境变量 `WSCF_CONFIG` 指定路径。

| 键 | 默认值 | 说明 |
|---|---|---|
| `llm.base_url` | `http://127.0.0.1:8000/v1` | vLLM 地址 |
| `llm.model` | `qwen2.5-7b-instruct-awq` | 模型名，须与 `--served-model-name` 一致 |
| `llm.max_tokens` | 1024 | 单次生成上限 |
| `llm.context_limit` | 2048 | 与 vLLM `--max-model-len` 一致的硬边界 |
| `asr.device` | `cpu` | 固定 CPU，见 ADR-0002 |
| `asr.model_dir` | `/home/xb/wscf/models/SenseVoiceSmall` | ASR 权重目录 |
| `emotion.device` | `cpu` | 固定 CPU |
| `emotion.model_dir` | `/home/xb/wscf/models/emotion2vec_plus_base` | 情绪权重目录 |
| `vector.device` | `cpu` | 固定 CPU |
| `vector.model_dir` | `/home/xb/wscf/models/bge-m3` | 向量权重目录 |
| `db.path` | `/home/xb/wscf/data/wscf.db` | SQLite 路径，**必须写绝对路径** |
| `media.root` | `/home/xb/wscf/data/clips` | 音频切片目录，**必须写绝对路径** |
| `grading.l1_rules` | `[button, tamper, explicit_danger]` | 硬信号规则 |

> 相对路径会按配置文件所在目录解析，容易落到 `config/data/` 下。一律写绝对路径。

> 服务单元必须设置 `Environment=CUDA_VISIBLE_DEVICES=`（空值），否则 CPU 侧的 torch 仍会初始化 CUDA 并占用约 2.4GB 显存，导致 vLLM 引擎崩溃。

### 5.2 边缘 `edge.yaml`

| 键 | 默认值 | 说明 |
|---|---|---|
| `center_url` | `http://CENTER_IP:8080` | 上报地址 |
| `box_id` | `BOX01` | 边缘盒编号 |
| `audio.source` | `file` | `file` / `mic` / `node` |
| `audio.input` | `demo-inputs/audio/*.wav` | 文件模式输入 |
| `kws.model_dir` | `models/kws-zipformer` | KWS 模型 |
| `kws.keywords` | `config/keywords.txt` | 词表，支持热更新 |
| `aed.model` | `~/wscf/models/panns-cnn14-audioset/model.onnx` | AED 模型（PANNs CNN14；需同目录 `model.onnx.data` + `class_labels_indices.csv`） |
| `aed.hop_ms` | `300` | 滑窗步长 |
| `cache.dir` | `data/cache` | 加密缓存目录 |
| `cache.retain_days` | `7` | 留存天数 |
| `cache.key_env` | `WSCF_CACHE_KEY` | 加密密钥来源环境变量 |

## 6. 自检

部署完成后依次执行，全部通过方可进入联调。

```bash
# C1 显存与服务
curl -s http://127.0.0.1:8000/v1/models | head
nvidia-smi --query-gpu=memory.used --format=csv

# C2 转写
python -m app.tools.transcribe demo-inputs/audio/sui-01.wav

# C3 情绪
python -m app.tools.emotion demo-inputs/audio/sui-01.wav

# C4 研判链路
curl -s -X POST http://127.0.0.1:8080/v1/ingest \
  -H 'Content-Type: application/json' \
  -d '{"type":"text","text":"我不想活了"}'

# C5 健康检查
curl -s http://127.0.0.1:8080/v1/health

# C6 边缘识别
python -m edge.main --selftest
```

| 检查 | 通过标准 |
|---|---|
| C1 | `/v1/models` 返回模型；显存占用 5.5 - 6.5GB |
| C2 | 输出非空中文文本，耗时 < 2 秒 |
| C3 | 返回 9 类情绪之一及分数 |
| C4 | 返回 `clue_id`，级别与样例预期一致 |
| C5 | 各组件就绪字段均为 true |
| C6 | 四类声学事件正确命中，KWS 命中关键词 |

## 7. 常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| vLLM 启动报 CUDA 架构不支持 | 驱动或 vLLM 版本过旧，Blackwell 未支持 | 升级驱动至 >= 580，安装最新 vLLM wheel；临时改用 Ollama + GGUF Q4，`base_url` 不变 |
| 显存 OOM | 上下文过大或并发过高 | 降低 `--max-model-len`，再降 `--gpu-memory-utilization` |
| 转写明显变慢 | CPU 被 bge-m3 占满 | 降低 bge-m3 常驻并发，或词库改为按需加载 |
| 边缘 KWS 不触发 | 词表路径或采样率不符 | 确认 16kHz 单声道，检查 `keywords.txt` 编码为 UTF-8 |
| 线索级别与预期不符 | 硬信号规则或提示词未校准 | 见 [verification.md](verification.md) 的校准步骤 |
