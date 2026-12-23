# 部署与运行

状态：已定稿 | 版本：1.1 | 更新：2026-12-08 | 责任人：实施组

相关文档：[tech-stack.md](tech-stack.md) · [api-contract.md](api-contract.md)

## 0. 当前实际部署（2026-12-08 校验）

生产流量仍只走 .156 / .142 两台；.147 是迁移验证中的新中心，不接生产流量。

| 角色 | 机器 | 地址 | 跑什么 |
|---|---|---|---|
| **边缘 + 数据 + portal** | wscf-node（i7-12700KF / 31G / 953G / Arch） | **192.168.1.156** | **PostgreSQL 18.7（唯一库）**、portal-admin:8501、portal-screen:8502、portal-ingest、边缘推理 wscf-edge（KWS / PANNs / SenseVoice / 情绪）、第二 vLLM Qwen3-4B-AWQ:8000 |
| **判断 + 推理（GPU）** | xb（RTX 5060 8G / 20 核 / 31G / Arch） | 192.168.1.142 | **wscf-api:8080（判级流水线/黑话/投票）**、vLLM（Qwen2.5-7B-AWQ，8000，仅内网） |
| 新中心（迁移验证） | whpa（Kylin V10 / 海光 C86 7380 32C / 124G） | 192.168.1.147 | PostgreSQL 18.7、portal-admin:8501、portal-screen:8502；**无 GPU**，wscf-api 与边缘未运行，**未接生产流量** |
| 前端联调 | 开发机 | 192.168.1.177 | 网关 8511/8512/8513，默认转发到 .156 |
| 节点 | XIAO ESP32-S3 Sense | 192.168.1.100 | 16k 单声道音频 -> .156:8765（节点接入未上生产） |

- 生产唯一 PostgreSQL 18.7 在 .156（`wscf_portal`：`core` + `public`）；wscf-api 在 .142 直连 .156；portal / ingest 在 .156。
- 边缘端 ASR（SenseVoice）与情绪（个人基线偏离）在 `.156` 实现：事件带 `text` / `emotion`，中心优先使用（见 api-contract §3.5）。
- **双卡异构共识**：.142 的 vLLM 跑 Qwen2.5-7B-AWQ（reviewer a）；.156 的 vLLM 跑 **Qwen3-4B-AWQ**（reviewer b/c，0.0.0.0:8000，unit=deploy/wscf-vllm.service）。
  8B-AWQ 在 8G 卡上放不下 2048 上下文（实测 OOM），故用 4B；实测投票阶段：1x7B+2x4B ≈0.65s（3x7B ≈0.75s）。
  Qwen3 需关闭思考链（API 侧对第二端点传 chat_template_kwargs.enable_thinking=false）。
  端到端（带文本热态）：1.36~1.40s → **0.93~0.95s**。
- 传感器（心率/加速度）**不参与判级、已确认删除**：事件契约 `sensor` 字段、`heart`/`fall` 事件类型随之移除（历史数据保留）。
- **判级现状（2026-12-08 校验）**：.142 `grading.mode=context` 已启用；硬信号 9 条（救命/捅死/自杀/想死/杀人了/上吊/烧炭/遗书/约死）、L2 门槛 55、黑话仅注释 0 分、时间/季节不参与；判级相关文件（`app/grading_context.py` / `app/pipeline.py` / `app/config.py`）与 master 一致，含 `c6a80b6` 的 P0 覆盖（快通道语境门 / 目标句 L2 兜底）。
- **portal P3/P4/P5（2026-12-06）**：大屏实时消息去等级 + 线索卡/筛选/仅新线索；边缘 `GET /v1/clips/<clip_ref>` + portal 音频代理；后台新增声线基准/黑话注入两页。构建、分发与 env 见 §8/§9。
- **8501/8502 重构与提速（2026-12-07/08）**：监室树、相关消息、黑话注入、解释面板双模型结论；大屏 SSE（`/api/screen/stream`，断线回退轮询）。
- **新中心 .147（2026-12-08）**：Kylin V10（Sword，内核 4.19.90）、Python 3.11.9 venv（`/opt/wscf/venv`）、PostgreSQL 18.7（`postgresql-18.service`）；`/opt/wscf/wscf` 源码与 web-dist 已部署，portal 8501/8502 已起，数据库已恢复；LLM 配置指向 .142（7B）/ .156（4B），无本地 GPU，wscf-api、portal-ingest 未运行。迁移方案见 [migration-plan-2026-12-08.md](migration-plan-2026-12-08.md)。

## 1. 硬件与网络

| 角色 | 设备 | 系统 | 网络 |
|---|---|---|---|
| 数据 + portal + 边缘 | i7-12700KF / 31G / 953G | Arch Linux | 192.168.1.156 |
| 判级 + GPU | RTX 5060 8GB / 20C / 31G / 938G | Arch Linux | 192.168.1.142 |
| 新中心（迁移验证） | 海光 C86 7380 32C / 124G / 7.3T + 447G × 2 | Kylin V10（Sword） | 192.168.1.147（未接生产流量） |
| 开发机 | — | — | 192.168.1.177 |
| 节点 | XIAO ESP32-S3 Sense | 固件 | 192.168.1.100 -> .156:8765 |

内网 192.168.1.0/24；节点到 .156、边缘到 .142 的单向可达即可；全环境不接入互联网，模型离线加载。

## 2. 环境准备

### 2.1 中心

生产两台 Arch 机器（.156 / .142）的系统 Python 为 3.14（vLLM 不支持），业务使用独立 Python 3.12（.142 为 python-build-standalone，.156 为 miniconda env）。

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
~/wscf/.venv/bin/pip install vllm fastapi uvicorn langgraph langchain-openai \
    funasr FlagEmbedding faiss-cpu sherpa-onnx onnxruntime numpy soundfile
```

> Arch 系统 Python 标记了 PEP 668（externally-managed），且系统源无 python312（AUR 不可达）。因此不要尝试修复系统 pip，直接使用上面的独立发行版。

### 2.1b 新中心 .147（Kylin V10）

已装：银河麒麟 V10（Sword，内核 4.19.90）、Python 3.11.9 venv（`/opt/wscf/venv`；系统 Python 3.7.9 未使用）、PostgreSQL 18.7（`postgresql-18.service`）。源码与 web-dist 在 `/opt/wscf/wscf`；systemd 单元 `wscf-portal-admin` / `wscf-portal-screen` 已启用。**无 GPU、未装 vLLM；langgraph/torch/funasr 等判级依赖也未安装。**

### 2.2 边缘

生产边缘与数据/portal 同机（.156），使用 miniconda env `wscf`（Python 3.12.16），依赖见 `requirements-edge.txt`；systemd 单元 `deploy/wscf-edge.service`。节点音频接入单元为 `deploy/wscf-edge-ingest.service`（:8765），当前已运行并接收节点上传（2026-12-08 修复缺失 config.py 后启动）。

## 3. 模型与资产

所有模型预先离线下载，放在 `models/` 下，不以任何方式在线拉取。

| 资产 | 目标目录 | 说明 |
|---|---|---|
| Qwen2.5-7B-Instruct-AWQ | `models/qwen2.5-7b-instruct-awq/` | 约 4.5GB |
| Qwen3-4B-AWQ | `models/Qwen3-4B-AWQ/` | .156 第二 vLLM（reviewer b/c） |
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
# 1) LLM 服务（生产用 systemd，见 §4.2）
vllm serve models/qwen2.5-7b-instruct-awq \
  --served-model-name qwen2.5-7b-instruct-awq \
  --host 0.0.0.0 --port 8000 \
  --max-model-len 2048 \
  --gpu-memory-utilization 0.95 \
  --max-num-seqs 3 \
  --no-enable-prefix-caching \
  --attention-backend TRITON_ATTN \
  --enforce-eager

# 参数约束（8GB 显存实测得出，勿改动，原因见 ADR-0001 §实测结论）
#   max-model-len 8192 或 gpu-memory-utilization 0.90 会因 KV cache 不足启动失败
#   --attention-backend TRITON_ATTN 不可省略：默认后端预留工作区后仅剩 0.11GiB 给 KV
#   --kv-cache-dtype fp8 会触发 FlashInfer JIT 编译，需要 nvcc，本机未装 CUDA toolkit

# 2) 业务服务
uvicorn app.main:app --host 0.0.0.0 --port 8080

# 3) 8501/8502 由 portal-admin / portal-screen 提供，见 §8/§9。
```

### 4.2 中心服务常驻（systemd）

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
ExecStart=/home/xb/wscf/.venv/bin/vllm serve /home/xb/wscf/models/qwen2.5-7b-instruct-awq --served-model-name qwen2.5-7b-instruct-awq --host 0.0.0.0 --port 8000 --max-model-len 2048 --gpu-memory-utilization 0.95 --max-num-seqs 3 --no-enable-prefix-caching --attention-backend TRITON_ATTN --enforce-eager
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

> 服务监听 0.0.0.0:8000，由内网/防火墙限制可达范围；对外由 FastAPI 统一入口暴露。

### 4.3 边缘

```bash
python -m edge.main --config edge.yaml
```

### 4.4 演示注入（可选）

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
| `llm.secondary.base_url` | `http://192.168.1.156:8000/v1` | 第二端点（4B）地址；reviewers `b,c` |
| `llm.max_tokens` | 1024 | 单次生成上限 |
| `llm.context_limit` | 2048 | 与 vLLM `--max-model-len` 一致的硬边界 |
| `asr.device` | `cpu` | 固定 CPU，见 ADR-0002 |
| `asr.model_dir` | `/home/xb/wscf/models/SenseVoiceSmall` | ASR 权重目录 |
| `emotion.device` | `cpu` | 固定 CPU |
| `emotion.model_dir` | `/home/xb/wscf/models/emotion2vec_plus_base` | 情绪权重目录 |
| `vector.device` | `cpu` | 固定 CPU |
| `vector.model_dir` | `/home/xb/wscf/models/bge-m3` | 向量权重目录 |
| `db.backend` | `postgres` | 唯一 PG 18.7 在 .156；以 `config/config.yaml` 为准 |
| `db.dsn` | — | .142 上为 `postgresql://wscf:***@192.168.1.156:5432/wscf_portal`（勿提交 git） |
| `db.schema` | `core` | pipeline 表 schema；portal 投影在 `public` |
| `media.root` | `/home/xb/wscf/data/clips` | 音频切片目录，**必须写绝对路径** |
| `grading.l1_rules` | `[explicit_danger]` | 硬信号规则：仅显式危险词（传感器类规则已删除） |
| `grading.mode` | `per_utterance`（代码默认） | 判级 v3 开关：`per_utterance` 旧逐句判级；`context` 快慢路径上下文判级。**.142 生产为 `context`** |
| `grading.hard_signals` | `[救命, 捅死, 自杀, 想死]` | 硬信号 9 词快通道；裸「打死」等只作软证据 |
| `grading.context_window_s` / `context_prev` / `context_next` | `60` / `2` / `2` | 慢路径上下文窗口（秒）与前/后句数 |
| `grading.slang_path` | `config/slang_terms.json` | 黑话语料路径（当前 4 条样例，可热加载；**仅注释、0 分**） |

> 相对路径会按配置文件所在目录解析，容易落到 `config/data/` 下。一律写绝对路径。

> 服务单元必须设置 `Environment=CUDA_VISIBLE_DEVICES=`（空值），否则 CPU 侧的 torch 仍会初始化 CUDA 并占用约 2.4GB 显存，导致 vLLM 引擎崩溃。

### 5.2 边缘 `edge.yaml`

| 键 | 默认值 | 说明 |
|---|---|---|
| `center_url` | `http://CENTER_IP:8080` | 上报地址 |
| `box_id` | `BOX01` | 边缘盒编号 |
| `audio.source` | `file`（代码默认；生产 .156 为 `none`） | `file` / `mic` / `none`（none=只收节点 HTTP 上传） |
| `audio.input` | `demo-inputs/audio/*.wav` | 文件模式输入 |
| `kws.model_dir` | `~/wscf/models/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01` | KWS 模型 |
| `kws.keywords` | `config/keywords.zh.txt` | 词表（248 条），支持热更新 |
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
| vLLM 启动报 CUDA 架构不支持 | 驱动或 vLLM 版本过旧，Blackwell 未支持 | 升级驱动（现网 620.85.02），安装匹配的 vLLM wheel |
| 显存 OOM | 上下文过大或并发过高 | 降低 `--max-model-len`，再降 `--gpu-memory-utilization` |
| 转写明显变慢 | CPU 被 bge-m3 占满 | 降低 bge-m3 常驻并发，或词库改为按需加载 |
| 边缘 KWS 不触发 | 词表路径或采样率不符 | 确认 16kHz 单声道，检查 `keywords.txt` 编码为 UTF-8 |
| 线索级别与预期不符 | 硬信号规则或提示词未校准 | 见 [verification.md](verification.md) 的校准步骤 |

## 8. Portal 与音频回听部署（P3~P5，2026-12-06）

### 8.1 前端构建（开发机）

```bash
bash scripts/portal/package_web.sh      # 产物 .deploy/web-dist.tar.gz（web-dist/{admin,screen,live}/）
```

admin = 后台 8501，screen = 大屏 8502；live 为 admin 构建中的实时监控页，生产未单独部署 8503。

### 8.2 分发与生效（中心机 .156）

```bash
tar xzf ~/wscf/deploy/web-dist.tar.gz -C ~/wscf   # -> ~/wscf/web-dist/{admin,screen,live}
sudo systemctl restart wscf-portal-admin wscf-portal-screen
bash scripts/portal/smoke_test.sh 127.0.0.1
```

服务单元用 `WSCF_PORTAL_WEB_DIST=/home/wscf/wscf/web-dist/admin|screen` 指定产物目录（`deploy/wscf-portal-*.service`）；运行期 env 读 `config/portal.env`（600，不入库）。

### 8.3 音频回听 env（P4）

| 变量 | 所在 | 说明 |
|---|---|---|
| `WSCF_EDGE_API` | portal `config/portal.env` | 边缘 API 基址；中心机与边缘同机时写 `http://127.0.0.1:8765`，跨机时写边缘地址 |
| `WSCF_EDGE_CLIP_TOKEN` | 边缘 `~/.config/wscf/edge.env` 与 portal `config/portal.env` 配同一值 | 边缘未配置该变量时退回 `ingest.allow_cidrs` 白名单；portal 以 `X-Edge-Token` 透传 |

- 边缘 `GET /v1/clips/<clip_ref>`：解密缓存返回 `audio/wav`，7 天保留；404 不存在/非法 ref、410 过期、403 token 不符。
- portal `GET /api/clues/{id}/audio`：代理边缘并写 `public.audit_log`（`action=audio.play`，screen 模式 actor=screen，admin 为 police_id）。
- 冒烟：`curl -s -o /tmp/a.wav -w '%{http_code}\n' -H "X-Edge-Token: $WSCF_EDGE_CLIP_TOKEN" http://127.0.0.1:8765/v1/clips/<clip_ref>`；或大屏点线索卡 ▶。

### 8.4 判级 v3 切换与回滚

生产 .142 已启用 `grading.mode=context`（2026-12-08 校验）；回滚只需改回 `per_utterance` 并重启。

```bash
# .142 config/config.yaml：grading.mode: context（生产现状；代码默认 per_utterance）
sudo systemctl restart wscf-api
# 回滚：改回 per_utterance 重启；改造前存档 tag pre-grading-v3-2026-12-06
```

> 演示全部使用真实事件时间，不改系统时间。黑话语料（`config/slang_terms.json`）由 8501 黑话注入页维护并同步 .142，**仅注释、0 分**；时间/季节不参与判级。
> 启用后核对：`grep -n 'LEVEL_THRESHOLDS' app/grading_context.py` 应为 `{"l1": 65, "l2": 55, "l3": 20}`；`hard_signals` 应为 4 条。

## 9. 8501/8502 重构与提速部署（2026-12-07/08）

构建与发布：

~~~bash
# 本地构建全部前端（admin+screen+live）
bash scripts/portal/package_web.sh

# 部署到 .156（portal 同源托管）并重启
scp .deploy/web-dist.tar.gz wscf@192.168.1.156:/home/wscf/
ssh wscf@192.168.1.156 'cd /home/wscf/wscf && rm -rf web-dist && tar xzf /home/wscf/web-dist.tar.gz && sudo systemctl restart wscf-portal-admin wscf-portal-screen'
~~~

环境变量（.156 config/portal.env）：

- WSCF_RECORD_API=http://192.168.1.100 ：声线基准页“板子录制”目标（板子 IP 变化时改这里；未配置回退 WSCF_EDGE_API）
- WSCF_EDGE_API=http://127.0.0.1:8765 ：音频回听/边缘探测
- WSCF_EDGE_CLIP_TOKEN ：与边缘一致
- WSCF_CENTER_API=http://192.168.1.142:8080 ：中心健康探测 + SSE 代理（默认值已可用）
- WSCF_CENTER_STREAM_CONNECT_TIMEOUT / READ_TIMEOUT / MAX_S ：SSE 代理超时（默认 3/30/600 秒，通常不用改）

大屏 SSE（2026-12-08，无新增服务/端口）：portal `GET /api/screen/stream` 用 httpx 异步流式代理中心 `/v1/stream`，上游事件统一改写为 `screen.changed`；前端收到后重拉 `/api/screen/state`。断线/超时自动回退轮询。验证：

~~~bash
curl -sN --max-time 2 http://127.0.0.1:8502/api/screen/stream | head -5   # 期望 retry: 3000 / event: screen.changed / data: {...}
curl -s http://127.0.0.1:8502/api/tree | head -c 300                      # 期望监区→监室→犯人
curl -s http://127.0.0.1:8502/api/clues/<id>/related | head -c 600        # 期望 factors 内含 7B=…；4B=…；原文引用
~~~

黑话语料跨机同步（.156 → .142）：

- deploy/wscf-slang-sync.service + .timer（每 15s 比对 sha256，变化才 scp）
- scripts/sync-slang-to-api.sh（手工执行同逻辑）
- .142 wscf-api 按 mtime 热加载 config/slang_terms.json，无需重启；黑话仅展示注释（0 分），不参与判级

数据库：portal 启动时自动执行 cell 表/列迁移与回填（失败 30s 重试）；也可手工执行 app/portal/sql/schema.sql。

回滚：前端解包上一版 web-dist 并重启；后端回退 app/portal 目录；语料有 .bak。

### 9.1 新中心 .147（迁移验证，未接生产流量）

- 源码与 web-dist 在 `/opt/wscf/wscf`，venv `/opt/wscf/venv`（Python 3.11.9），PostgreSQL 18.7（`postgresql-18.service`）；
- 已启用 `wscf-portal-admin` / `wscf-portal-screen`；`wscf-api`、`portal-ingest`、边缘均未运行；
- 无 GPU，不跑本地 vLLM；配置中的 LLM 指向 .142（7B）/ .156（4B）；
- 生产节点/边缘指向未改，.147 不接生产流量。
