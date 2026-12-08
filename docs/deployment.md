# 部署与运行

状态：已定稿 | 版本：1.0 | 更新：2026-11-25 | 责任人：实施组

相关文档：[tech-stack.md](tech-stack.md) · [api-contract.md](api-contract.md)

## 0. 当前实际部署（2026-12-05 迁移后）

> **数据库口径（已定）：唯一 PostgreSQL；不使用达梦（DM8）。** 旧的达梦方案与脚本已归档（docs/_archive/dm-migration-plan.md、scripts/_archive/dm/）。SQLite 为历史写库，**已于 P4 归档**，全系统只有 1 个 PG 实例（详见 [pg-only-migration.md](pg-only-migration.md)）。

| 角色 | 机器 | 地址 | 跑什么 |
|---|---|---|---|
| **边缘 + 数据库** | wscf-node（i7-12700KF / 31G / 953G / Arch） | **192.168.1.156** | **PostgreSQL（唯一库）**、portal-admin:8501、portal-screen:8502、portal-ingest、边缘推理（ingest:8765 / KWS / PANNs / SenseVoice / 情绪） |
| **判断 + 推理（GPU）** | xb（RTX 5060 8G / 20 核 / 31G / Arch） | 192.168.1.142 | **wscf-api:8080（判级流水线/黑话/投票）**、vLLM（Qwen2.5-7B-AWQ，8000 对内网开放） |
| 前端 | 开发机 | 192.168.1.177 | 网关 8511/8512/8513，默认转发到 .156 |
| 节点 | ESP32-S3 | 192.168.1.100 | 4s 分片音频 -> **.156:8765**（固件 EDGE_URL 已改为 .156） |

- 边缘端 ASR（SenseVoice）与情绪（基线偏离）在 `.156` 实现：事件带 `text` / `emotion`，中心优先使用（见 api-contract §3.5）。
- **双卡异构共识（2026-12-05）**：.142 的 vLLM 跑 Qwen2.5-7B-AWQ（reviewer a）；.156 的 vLLM 跑 **Qwen3-4B-AWQ**（reviewer b/c，127.0.0.1:8000，unit=deploy/wscf-vllm.service）。
  8B-AWQ 在 8G 卡上放不下 2048 上下文（实测 OOM），故用 4B；实测投票阶段：1x7B+2x4B ≈0.65s（3x7B ≈0.75s）。
  Qwen3 需关闭思考链（API 侧对第二端点传 chat_template_kwargs.enable_thinking=false）。
  端到端（带文本热态）：1.36~1.40s → **0.93~0.95s**。
- **.164（uw）已退出项目**：wscf-edge / wscf-edge-ingest 已 stop + disable，仅保留数据备查；边缘职责全部由 .156 承担。
- 传感器（心率/加速度）**不参与判级、已确认删除**：事件契约 `sensor` 字段、`heart`/`fall` 事件类型随之移除（历史数据保留）。
- 项目运行机器只有两台 Arch + RTX 5060：**.156（边缘+DB+portal）** 与 **.142（判级+vLLM）**；.177 为开发机，服务由人工启动。
- 迁移状态（2026-12-05 晚）：**P1~P4 全部完成**。P1：PG `core` schema + 数据迁移；P2：`app/db.py` 双后端 + 双写（18/18 一致性测试）；P3：全量重同步（4499 行，与 SQLite 主键/哈希一致）、ingest 改读 PG `core`、`WSCF_DB_BACKEND=postgres` 单库；P4：wscf-api 迁至 .142 直连 .156 PG、.156 的 wscf-api 已 disable、SQLite 文件归档到 `/home/wscf/backup/wscf.db.archived-p4-*`。
- 现在：**唯一 PG（.156），wscf-api 在 .142，portal/ingest/边缘在 .156**；ingest 从 `core` 增量投影到 `public`，portal 代码不改。
- ingest 数据源切换后 portal 仍写 `public` schema（ingest 从 `core` 增量投影到 `public`，portal 代码不改）。
- 回滚：SQLite 文件已归档，回滚需「恢复归档 + 后端改回 sqlite + 启用 .156 的 wscf-api」，详见 [pg-only-migration.md](pg-only-migration.md) §5。
- **判级 v3（2026-12-06）**：后端已实现并部署 .142（`app/grading_context.py`、`app/slang_matcher.py`、`config/slang_terms.json` 4 条样例）；`grading.mode=per_utterance` 为默认，`context` 为可选的快慢路径上下文判级；改造前存档 tag `pre-grading-v3-2026-12-06`。
- **portal P3/P4/P5（2026-12-06）**：大屏实时消息去等级 + 线索卡/筛选/仅新线索；边缘 `GET /v1/clips/<clip_ref>` + portal 音频代理；后台新增「演示案例」「黑话规则」两页。构建、分发与 env 见 §8。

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
| `grading.mode` | `per_utterance` | 判级 v3 开关：`per_utterance` 旧逐句判级；`context` 快慢路径上下文判级（可选） |
| `grading.slang_path` | `config/slang_terms.json` | 黑话语料路径（当前 4 条样例，可热加载） |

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

## 8. Portal 与音频回听部署（P3~P5，2026-12-06）

### 8.1 前端构建（开发机）

```bash
bash scripts/portal/package_web.sh      # 产物 .deploy/web-dist.tar.gz（web-dist/{admin,screen,live}/）
```

admin = 后台 8501，screen = 大屏 8502（live 为 8503 实时监控，可选）。

### 8.2 分发与生效（中心机 .156）

```bash
tar xzf ~/wscf/deploy/web-dist.tar.gz -C ~/wscf   # -> ~/wscf/web-dist/{admin,screen,live}
sudo systemctl restart wscf-portal-admin wscf-portal-screen
bash scripts/portal/smoke_test.sh 127.0.0.1
```

服务单元用 `WSCF_PORTAL_WEB_DIST=/home/xb/wscf/web-dist/admin|screen` 指定产物目录（`deploy/wscf-portal-*.service`）；运行期 env 读 `config/portal.env`（600，不入库）。

### 8.3 音频回听 env（P4）

| 变量 | 所在 | 说明 |
|---|---|---|
| `WSCF_EDGE_API` | portal `config/portal.env` | 边缘 API 基址；中心机与边缘同机时写 `http://127.0.0.1:8765`（`config/portal.env.example` 里的 .164 旧值已不适用） |
| `WSCF_EDGE_CLIP_TOKEN` | 边缘 `~/.config/wscf/edge.env` 与 portal `config/portal.env` 配同一值 | 边缘未配置该变量时退回 `ingest.allow_cidrs` 白名单；portal 以 `X-Edge-Token` 透传 |

- 边缘 `GET /v1/clips/<clip_ref>`：解密缓存返回 `audio/wav`，7 天保留；404 不存在/非法 ref、410 过期、403 token 不符。
- portal `GET /api/clues/{id}/audio`：代理边缘并写 `public.audit_log`（`action=audio.play`，screen 模式 actor=screen，admin 为 police_id）。
- 冒烟：`curl -s -o /tmp/a.wav -w '%{http_code}\n' -H "X-Edge-Token: $WSCF_EDGE_CLIP_TOKEN" http://127.0.0.1:8765/v1/clips/<clip_ref>`；或大屏点线索卡 ▶。

### 8.4 判级 v3 切换与回滚

```bash
# .142 config/config.yaml：grading.mode: context（默认 per_utterance）
sudo systemctl restart wscf-api
# 回滚：改回 per_utterance 重启；改造前存档 tag pre-grading-v3-2026-12-06
```

> 演示用「案例回放」（`core.clues demo=1`，后台「演示案例」页），不改系统时间；黑话语料只读页读同一份 `config/slang_terms.json`。
