# 技术栈

状态：与当前代码/现网一致（2026-12-08）｜责任人：架构组

相关文档：[architecture.md](architecture.md) · [deployment.md](deployment.md) · [tech-stack-oop.md](tech-stack-oop.md) · [multilevel-grading.md](multilevel-grading.md) · [portal-api.md](portal-api.md)

本文只写当前实际使用的技术栈；不写历史选型、MVP/正式版差异或计划。

## 1. 运行环境

| 角色 | 机器/设备 | 实际规格 | 运行内容 |
|---|---|---|---|
| 边缘 + 数据 + Portal | 192.168.1.156（wscf-node） | i7-12700KF / 31G / Arch Linux / RTX 5060 8G | PostgreSQL 18.7、portal-admin:8501、portal-screen:8502、portal-ingest、wscf-edge、wscf-edge-ingest:8765、vLLM Qwen3-4B:8000 |
| 判级 + 主 LLM | 192.168.1.142（xb） | RTX 5060 8G / 31G / Arch Linux | wscf-api:8080、vLLM Qwen2.5-7B:8000 |
| 感知节点 | 192.168.1.100（XIAO ESP32-S3 Sense） | PDM 麦、16k 单声道、WiFi | 采集、能量触发、4s 分片 HTTP 上传 |
| 新中心（迁移验证） | 192.168.1.147（wscf-center） | Hygon C86 7380 32C/64T、124G、Kylin V10 SP2、7.3T 数据盘、无 GPU | PostgreSQL 18.7、portal-admin:8501、portal-screen:8502；未接生产流量、wscf-api/ingest 未启动 |

## 2. 中心技术栈

| 组件 | 选型 | 版本/形态 | 用途 |
|---|---|---|---|
| OS | Arch Linux（生产）；银河麒麟 V10 SP2（新中心） | 滚动 / 4.19 内核 | 宿主机 |
| Python | 3.12.16（生产）；3.11.9（新中心 venv） | venv 隔离 | 应用运行时 |
| API/编排 | FastAPI + Uvicorn；LangGraph StateGraph | 0.136.x / 0.54.x | REST/SSE、判级状态图 |
| LLM 推理 | vLLM | 0.34.0 | OpenAI 兼容服务 |
| LLM 权重 | Qwen2.5-7B-Instruct-AWQ（.142）；Qwen3-4B-AWQ（.156） | AWQ 4bit | 7B+4B 委员会语义 |
| 数据库 | PostgreSQL 18.7；单库 wscf_portal（core + public） | psycopg3 | 事件/线索/证据/门户投影 |
| 向量 | bge-m3 + FAISS | CPU fp32 | 黑话/相似检索 |
| ASR | FunASR / SenseVoice-Small | CPU | 整句转写 |
| 情绪 | 个人基线偏离（numpy DSP） | CPU | 情绪偏离证据 |
| 声学 | PANNs CNN14 | ONNX Runtime CPU | 尖叫/撞击/玻璃/金属 |
| 门户 | FastAPI + Uvicorn + psycopg3 | 8501/8502 | 读模型、SPA 托管、SSE 代理、音频代理 |
| 前端 | React 18 + TypeScript + Vite + Ant Design 5 + TanStack Query | 静态产物 | 8501 后台、8502 大屏 |
| 实时 | SSE /api/screen/stream + 1s 轮询兜底 | 同源代理 | 线索/转写变更通知 |
| 部署 | systemd + SSH；无 Docker | 服务单元 | 常驻与重启 |

## 3. 边缘技术栈

| 组件 | 选型 | 版本/形态 | 用途 |
|---|---|---|---|
| 接入服务 | Python 3.12；标准库 ThreadingHTTPServer | :8765 | 节点上传、/health、/v1/clips、/admin |
| 断句 | UtteranceBuffer + 能量触发 | 静音 1.5s（2026-12-08 19:51 生产切换） | 连续语音合并 |
| KWS | sherpa-onnx KWS Zipformer 3.3M | 248 词、CPU | 流式关键词命中 |
| 声学事件 | PANNs CNN14 | ONNX Runtime CPU | 4 类事件 |
| ASR | FunASR SenseVoice-Small | CPU | 整句转写 |
| 情绪 | 个人基线偏离（numpy DSP） | CPU | 情绪标签/持续偏离 |
| 缓存 | 本地目录 + AES-256-GCM | 7 天滚动 | 片段回听/断网补发 |
| 上报 | HTTP + JSON | 内网 | NodeEvent 上报中心 |

## 4. 节点技术栈

| 组件 | 选型 | 用途 |
|---|---|---|
| 开发 | Arduino / Seeed XIAO ESP32-S3 BSP | 固件 |
| 音频 | PDM 16kHz 单声道 | 采集、能量触发、4s 分片 |
| 通信 | WiFi HTTP | 上传到边缘 :8765 |
| 传感器 | 无（心率/加速度/按键/防拆未使用） | — |

## 5. 数据与存储

| 项 | 当前 |
|---|---|
| 唯一数据库 | PostgreSQL 18.7（.156）；core 为判级源，public 为门户投影 |
| 关键表 | core.events/transcripts/clues/evidence/votes/ledger；public.message/clue/verdict/inmate/cell/device/staff/audit_log |
| 线索字段 | context_refs JSONB、audio_ref、grade_status、session_id、demo |
| 音频 | 边缘加密缓存 7 天；portal 代理回听 |
| 投影 | portal-ingest 从 core 增量写 public，不反向写 core |

## 6. 资源预算（实测）

| 项 | 实际 |
|---|---|
| 7B 推理 GPU | RTX 5060 8G；AWQ 权重约 5.5G + KV（2048，并发 1）约 1.5G，总约 6.1G |
| 4B 推理 GPU | RTX 5060 8G；总占用约 6.1G |
| 上下文 | 2048（8G 卡硬边界） |
| 新中心内存 | 124G（PG + portal 当前约 1.2G 使用） |
| 新中心磁盘 | 系统盘 392G；数据盘 7.3T（挂在 /var/lib/docker，当前空） |

## 7. 选型理由

- 边缘 CPU 推理：现场离线、低功耗；KWS/PANNs/ASR 不依赖 GPU；
- 中心 7B+4B：8G 卡能跑 AWQ；双模型互补（7B 精度、4B 召回）；
- PostgreSQL 单库 core+public：事务、并发、JSONB 一体；portal 只读投影；
- FastAPI + React：接口/页面分离，静态产物好部署；
- SSE：比 WebSocket 简单，断线可回退轮询；
- systemd + 无 Docker：离线现场依赖少，升级/回滚直接换代码/单元。

## 8. 当前约束

- 8G 显存限制上下文 2048、并发有限；
- 边缘 KWS 只能识别词表内短语（248 条），词表外靠 ASR + 中心语义；
- 新中心 .147 无 GPU、无 wscf-api/ingest，未接生产流量；
- 生产边缘与 portal 同机 .156；.142 只跑判级+7B。
