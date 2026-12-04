# 技术栈

状态：已定稿 | 版本：1.1 | 更新：2026-12-02 | 责任人：架构组

相关文档：[architecture.md](architecture.md) · [deployment.md](deployment.md) · [adr/](adr/)

## 1. 硬件基线

| 设备 | 规格 | 来源 | 用途 |
|---|---|---|---|
| 中心服务器 | RTX 5060 8GB GDDR7（8151 MiB 可用），内存 31 GiB，20 核，Arch Linux，NVMe 938G | 已有，已按服务器模式交付 | LLM 推理、流水线、存储、看板 |
| 边缘盒 | UN-LAB-HS12G，i5 + 16GB + 1TB SSD | 已有，不更换 | 关键词与声学事件识别、缓存、上报 |
| 感知节点 | Seeed XIAO nRF52840 Sense（PDM 麦 + 6 轴 IMU + BLE） | 待采购 | 采集原型，能量/加速度/按键触发 |
| 心率模块 | MAX30102 | 待采购 | 心率采集，需皮肤直接接触 |
| 现场录音 | USB 麦克风 | 待采购 | 演示与联调输入 |

## 2. 中心技术栈

| 组件 | 选型 | 版本约束 | 用途 | 替代方案 | 决策 |
|---|---|---|---|---|---|
| OS | Arch Linux | 滚动 | 宿主机（已按服务器模式交付） | Ubuntu 24.04 | - |
| GPU 驱动 | NVIDIA 驱动 | >= 580 | 支持 Blackwell | - | ADR-0001 |
| LLM 推理 | vLLM | 最新 official wheel | OpenAI 兼容服务 | llama.cpp / Ollama | ADR-0001 |
| LLM 权重 | Qwen2.5-7B-Instruct-AWQ | INT4 | 多智能体研判 | Qwen3-8B-AWQ | ADR-0001 |
| 编排 | LangGraph + langchain-openai | 最新 | 多智能体状态图 | 手写状态机 | ADR-0001 |
| Python | 3.12.16 独立发行版 | venv | 运行时（系统 3.14 不被 vLLM 支持） | - | ADR-0001 |
| 语音识别 | FunASR / SenseVoice-Small | CPU 模式 | 整句转写 | Whisper large-v3 | ADR-0002 |
| 声学情绪 | emotion2vec+ base | CPU 模式 | 情绪证据通道 | wav2vec2 微调 | ADR-0002 |
| 向量模型 | bge-m3 | CPU，fp32 | 黑话词库检索 | bge-large-zh-v1.5 | ADR-0002 |
| 向量索引 | FAISS | CPU | 黑话检索 | 内存暴力检索 | ADR-0004 |
| 接入服务 | FastAPI + Uvicorn | 最新 | REST / SSE | Flask | - |
| Portal 后端 | FastAPI + Uvicorn + psycopg3 | 最新 | 管理数据 API、ETag、SPA 托管、SQLite→PG 同步 | Flask / Django | [portal.md](portal.md) |
| 存储 | SQLite（流水线）+ PostgreSQL（portal） | SQLite 3.x / PG 16+ | 事件/线索/台账；管理数据与大屏消息副本 | TimescaleDB | ADR-0004 + [portal.md](portal.md) |
| Portal 数据库 | PostgreSQL | 18.7（Arch） | 库 `wscf_portal`，127.0.0.1:5432，仅本机监听 | TimescaleDB | [portal.md](portal.md) |
| 前端 | React 18 + TypeScript + Vite + Ant Design 5 + TanStack Query | 最新 | 管理后台(8501)；大屏(8502，手写 CSS) | Streamlit（旧值班看板，已停用） | ADR-0005 → [portal.md](portal.md) |
| 音频留档 | 本地目录 | - | 切片与证据 | MinIO | ADR-0004 |

## 3. 边缘技术栈

| 组件 | 选型 | 版本约束 | 用途 | 替代方案 | 决策 |
|---|---|---|---|---|---|
| 关键词识别 | sherpa-onnx KWS Zipformer 3.3M | int8 中文模型 | 流式关键词命中 | WeKws 自训 | ADR-0003 |
| 声学事件 | **PANNs CNN14**（2026-11-27 起） | ONNX Runtime（CPU） | 尖叫、撞击、玻璃、金属摩擦 | 旧选型 CED/YAMNet | ADR-0006（取代 ADR-0003 的 AED 部分） |
| 推理后端 | ONNX Runtime | CPU EP | 模型执行 | OpenVINO | ADR-0003 |
| 音频输入 | ALSA / 文件回放 | - | 采集 | PulseAudio 回环 | - |
| 上报 | HTTP + JSON（requests） | - | 事件上报 | MQTT | ADR-0004 |
| 缓存 | 本地目录 + AES-256-GCM | - | 7 天滚动 | - | - |

## 4. 节点技术栈

| 组件 | 选型 | 用途 |
|---|---|---|
| SDK | nRF Connect SDK / Arduino (Seeed BSP) | 固件开发 |
| 音频 | PDM 16kHz 单声道 | 能量阈值判定与切片 |
| 传感器 | LSM6DS3（板载 6 轴） | 跌倒与剧烈晃动 |
| 通信 | BLE（首选）/ 串口直连（调试） | 事件上报 |

> 节点侧不做识别。固件只输出能量、加速度峰值、按键、防拆四类事件。

## 5. 资源预算

### 5.1 显存（8GB，实测值）

| 占用项 | 实测 |
|---|---|
| 权重 + 非 torch 开销 | 5.47 GiB |
| KV cache（2048 上下文，并发 1） | 1.49 GiB |
| 进程总占用 | 6.13 - 6.15 GiB |
| 设备总显存 | 7.94 GiB（8151 MiB） |
| 余量 | 约 1.8 GiB |

> 上下文上限 2048、并发 1，是 8GB 卡的硬边界，详见 ADR-0001「实测结论」。

### 5.2 内存（≥32GB 要求）

| 占用项 | 估算 |
|---|---|
| SenseVoice-Small | < 1 GB |
| emotion2vec+ base | < 1 GB |
| bge-m3（fp32） | 2.2 GB |
| FastAPI + Streamlit + Python | 1 - 2 GB |
| Portal（uvicorn ×3 + PostgreSQL） | 实测约 0.4 GB（admin 85 MB / screen 47 MB / ingest 21 MB / PG RSS 276 MB） |
| 系统与缓存 | 4 GB |

## 6. MVP 与正式版差异

| 组件 | MVP | 正式版 | 差异原因 |
|---|---|---|---|
| 消息总线 | HTTP + JSON | MQTT / EMQX（TLS + 设备鉴权 + 断点续传） | 演示单边缘，无需弱网保障 |
| 对象存储 | 本地目录 | MinIO（生命周期、防删） | 合规留存要求 |
| 数据库 | SQLite（流水线）+ PostgreSQL（portal，已落地） | PostgreSQL + TimescaleDB（全量） | 并发与时序查询 |
| 向量库 | FAISS | Milvus / Chroma（增量、权限） | 词库治理 |
| 前端 | React 18 + Ant Design 5（2026-12-02 已落地） | React + Ant Design（多角色、审计） | 生产级 UI 与权限 |
| 视频联动 | 本地视频文件 | GB28181 / ONVIF 实时流 | 演示无摄像头接入 |
| 队列 | 进程内队列 | Redis / Celery | 并发与重试 |
| 节点 | XIAO 开发板 | 定制 nRF52840 板（PPG、防拆、供电、IP67） | 开发板非量产形态 |
