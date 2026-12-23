# 用“模块/角色”的视角读 WSCF

状态：与当前代码一致（2026-12-08）｜配套：[tech-stack.md](tech-stack.md) · [multilevel-grading.md](multilevel-grading.md) · [architecture.md](architecture.md)

本文不是 OOP 代码，也不是类图；而是把系统拆成**几个有明确输入/输出/职责的模块**，让第一次接触项目的人能像读对象一样读它：
- 每个模块**负责什么、不做什么**；
- 输入是什么、输出是什么、数据长什么样；
- 模块之间靠什么接口连接；
- 出问题时该去哪一层查。

## 0. 术语速查（给新读者）

| 词 | 解释 |
|---|---|
| NodeEvent | 边缘识别完一段话后，发给中心的一条 JSON 事件。 |
| KWS | 关键词识别：在音频里直接匹配词表短语，不是语音转文字。 |
| AED / PANNs | 声学事件识别：尖叫/撞击/玻璃/金属，不关心说了什么。 |
| ASR | 语音转文字（SenseVoice）。 |
| LLM | 大语言模型（Qwen2.5-7B / Qwen3-4B）。 |
| core / public | PostgreSQL 的两个 schema：core 是判级源，public 是门户读模型。 |
| Clue（线索） | 判级后的结果对象：等级、分数、证据、上下文、音频引用。 |
| 快路径 / 慢路径 | 不调 AI 的即时处理 / 调 7B+4B 的上下文判级。 |
| 候选 | 满足硬信号/软词/声学/持续情绪的句子，才进慢路径。 |
| SSE | 服务器推送：大屏收到“有变化”就刷新，不用一直轮询。 |
| PG | PostgreSQL 数据库。 |

## 1. 一张图看懂

```mermaid
flowchart LR
  N[采集节点] -->|音频分片| E[边缘识别]
  E -->|NodeEvent| C[中心判级]
  C -->|Clue| DB[(PostgreSQL)]
  DB -->|投影| P[Portal 读模型]
  P -->|API/SSE| UI[8501/8502]
  UI -->|复核/播放| A[处置与审计]
```

## 2. 五个模块（按“对象”理解）

### 2.1 采集节点（Node）
- **职责**：采集声音、按能量触发切 4 秒分片、通过 WiFi HTTP 上传。
- **输入**：麦克风 PDM 音频。
- **输出**：PCM16 16k 单声道分片 + 节点标识（node_id/ts/seq）。
- **接口**：HTTP POST 到边缘 :8765。
- **不做什么**：不识别关键词、不做 ASR、不做判级。

### 2.2 边缘识别（Edge）
- **职责**：收音频、断句（静音 1.5s 收尾）、KWS、PANNs 声学事件、SenseVoice ASR、情绪基线偏离；加密缓存 7 天；上报中心。
- **输入**：节点音频分片。
- **输出**：**NodeEvent**（一段话的识别结果）。
- **接口**：HTTP 接收节点；HTTP 上报中心 /v1/events；/v1/clips 供回听。
- **不做什么**：不做上下文判级、不调 LLM。

NodeEvent 的关键字段：
```json
{
  "event_id": "cell-07-...",
  "node_id": "cell-07-bed-01",
  "ts": 1796690000000,
  "trigger": "keyword",
  "kws": ["我不行了"],
  "aed": [{"event": "scream", "conf": 0.82}],
  "audio": {"clip_ref": "BOX01/20261208/..."},
  "text": "转写文本",
  "emotion": {"label": "fearful", "score": 0.7}
}
```

### 2.3 中心判级（Center）
- **职责**：快路径落库 + 硬信号/软词/候选；慢路径取上下文、7B+4B 委员会、guard、评分、封顶、B 兜底；出线索。
- **输入**：NodeEvent。
- **输出**：Clue（L1/L2/L3/不出 + 证据 + 上下文 + 音频引用）。
- **接口**：HTTP /v1/events 接收；内部调用 vLLM OpenAI 接口；写 PostgreSQL core。
- **不做什么**：不直接采集音频、不直接展示页面。

判级内部还可再拆成“小对象”：
| 小对象 | 输入 | 输出 |
|---|---|---|
| 快路径 | NodeEvent | Transcript + 信号 + 候选 |
| 上下文窗口 | 当前句 + 历史 | 前2/后2/60s |
| 语义委员会 | 上下文 | 7B/4B 语义 + 引用 |
| guard | 语义结果 | 修正后的语义 |
| 评分器 | 因子 | 分数/等级/封顶 |
| 线索装配 | 决策 | Clue + evidence |

### 2.4 存储与门户（Store/Portal）
- **职责**：core 存判级源；portal-ingest 投影到 public；Portal API 提供读模型、筛选、相关消息、音频代理、复核；React 页面展示。
- **输入**：core 的线索/消息/证据。
- **输出**：ScreenState / ClueItem / RelatedPayload JSON；SSE 变更通知；复核状态回写。
- **接口**：/api/clues、/api/screen/state、/api/screen/stream、/api/clues/{id}/related、/api/clues/{id}/audio、/api/clues/{id}/review。
- **不做什么**：不在页面里做判级；不直接读边缘音频文件。

### 2.5 处置（Action）
- **职责**：L1 告警/推送；L2 人工复核；L3 留档；音频回听；审计。
- **输入**：Clue + 用户操作。
- **输出**：推送记录、复核状态、audit_log。
- **接口**：/api/push、/api/clues/{id}/review、SSE alarm。

## 3. 一次完整请求的“调用链”

```mermaid
sequenceDiagram
  participant Node
  participant Edge
  participant Center
  participant DB
  participant Portal
  Node->>Edge: 音频分片
  Edge->>Edge: 断句/KWS/AED/ASR/情绪
  Edge->>Center: NodeEvent
  Center->>DB: 快路径落库
  alt 硬信号
    Center->>DB: L1 线索
  else 候选
    Center->>Center: 上下文 + 7B/4B + guard + 评分
    Center->>DB: L1/L2/L3 或不出
  end
  DB-->>Portal: core -> public
  Portal-->>Node: （展示/复核，不回到节点）
```

## 4. 数据契约（看字段就知道到哪层）

| 数据 | 产生方 | 关键字段 | 消费方 |
|---|---|---|---|
| 音频分片 | Node | node_id/ts/seq/pcm | Edge |
| NodeEvent | Edge | event_id/node_id/ts/trigger/kws/aed/audio/text/emotion | Center |
| Transcript | Center 快路径 | ts/node_id/text/emotion | 慢路径、Portal 消息 |
| Candidate | Center | ts/text/hard_terms/keyword_hits/acoustic/sustained | 慢路径 |
| SemanticResult | Center 慢路径 | primary/secondary/combined/evidence_quote | guard、评分 |
| Clue | Center | clue_id/level/score/risk_dir/context_refs/audio_ref/grade_status | DB、Portal、推送 |
| ScreenState | Portal | messages/clues/stats/inmates | 大屏 |
| RelatedPayload | Portal | factors/messages/context_refs/audio_url | 解释面板 |

## 5. 怎么读代码（给新人的顺序）

1. 先看本文件，知道 5 个模块；
2. 看 [tech-stack.md](tech-stack.md)，知道每层用什么技术；
3. 看 [multilevel-grading.md](multilevel-grading.md)，知道中心怎么判；
4. 看代码：
   - 节点：firmware/（C++）
   - 边缘：edge/ingest_server.py、edge/main.py、edge/kws.py、edge/aed.py、edge/asr.py
   - 中心：app/main.py、app/pipeline.py、app/grading_context.py
   - Portal：app/portal/、web/apps/admin、web/apps/screen
5. 看 [portal-api.md](portal-api.md) 对接口，[deployment.md](deployment.md) 对部署。

## 6. 替换/扩展时的“边界”

| 想改什么 | 改哪层 | 不需要动 |
|---|---|---|
| 换 LLM 模型 | 中心 config.yaml 的 base_url/model | 边缘/Portal |
| 加判级因子 | app/grading_context.py + pipeline | 边缘/Portal |
| 换页面样式 | web/apps/admin 或 screen | 中心/边缘 |
| 加音频回听 | edge/ingest_server.py + portal clues.py | 判级 |
| 换 KWS 词表 | config/keywords.zh.txt + 边缘重启 | 中心/Portal |
| 换数据库/读模型 | app/db.py、portal-ingest | 节点/边缘 |

## 7. 一句话

**把系统当成 5 个对象：采集器、识别器、判级器、存储/门户、处置；每个对象只做自己的事，靠 NodeEvent / Clue / API 三种契约连接。**
