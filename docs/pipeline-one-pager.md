> 历史档案：仅记录当时决策，不代表当前实现；当前实现以 docs/README.md 为准。

# 一图两版：思维流程图 · 技术栈关键词

状态：汇报用 | 更新：2026-11-30 | 责任：研发组 | 图：`pipeline-flow.svg` / `pipeline-flow.png`

同一套链路的两种讲法：**版一**按"信息怎么流、在哪里做判断"讲；**版二**按"用了什么技术、参数是多少"讲。

---

## 版一：思维流程图

![流程](pipeline-flow.png)

```mermaid
flowchart LR
  subgraph N["① 感知节点 ESP32-S3"]
    A1["持续采集<br/>PDM 16kHz/16bit"] --> A2["4 秒分片<br/>HTTP 上传"]
  end
  subgraph E["② 边缘盒（唯一门控者）"]
    B1["滚动缓冲<br/>2 s 重叠窗"] --> B2["KWS 关键词<br/>248 词"]
    B1 --> B3["AED 声学事件<br/>4 类 + Speech 概率"]
    B2 --> B4{"三分类门控"}
    B3 --> B4
    B4 -->|keyword / acoustic| R1["上报中心"]
    B4 -->|segment 有人声| R1
    B4 -->|drop 静音| R2["丢弃 + 删片段"]
  end
  subgraph C["③ 中心：接入 + 语义（xb .142）"]
    C1["POST /v1/events<br/>落库（SQLite 过渡）+ 切片"] --> C2["直接用边缘 text（ASR）"]
    C2 --> C3["直接用边缘 emotion（基线偏离）"]
    C3 --> C4["黑话 bge-m3 + FAISS"]
    C4 --> C5["词表扫描<br/>77 硬信号 + 233 两级"]
  end
  subgraph G["④ 语境门控"]
    G1["影视/新闻/歌词/否定/转述<br/>→ 降级"] --> G2{"硬信号？一级词？"}
  end
  subgraph V["⑤ 复核 + 定级 + 处置"]
    V1["三员投票<br/>Qwen2.5-7B-AWQ"] --> V2{"定级"}
    V2 -->|"L1"| V3["立即推送 + 大屏 + 签收"]
    V2 -->|"L2 / L3"| V4["留档不推"]
    V4 -->|"L3 情绪满 5 次"| V3
  end
  A2 --> B1
  R1 --> C1
  C5 --> G1
  G2 --> V1
```

### 文字版流程（可直接照着讲）

1. **节点**：一直采集，每 4 秒一片往边缘送，不判断"要不要报"。
2. **边缘**：先听有没有关键词（KWS）、有没有异常声响（AED），再把人声、关键词、声学事件、静音分成四类：
   命中关键词/声学事件必报；**只有人声也报**（中心要拿音频做转写和情绪）；纯静音直接丢。
3. **中心**：接收边缘已转好的文字与情绪（ASR/情绪在 .156 边缘做），查黑话、扫两张词表。
4. **语境门控**：影视/新闻/歌词/否定/转述里的危险词不算硬信号；句首第一人称、无转述标记的才算。
5. **语义复核**：三个审核员（语义/感知/反误报）各看一遍投票，判断在不在现场、有多确定。
6. **定级**：L1 立即推送并签收；L2 留档不推；L3 只留档，但窗口内满 5 次负面情绪会升 L1。

> ⚠ 图上橙色框标出的 `P0 待补`：目前语境门控只作用在 77 条硬信号词上，
> **233 条两级词表的计分扫描还没过这道门**（「电视里说杀人了」当前仍会得 10 分→L1）。

---

## 版二：技术栈关键词（文字版）

### ① 感知节点（ESP32-S3 / XIAO ESP32S3 Sense）

- 采集：PDM 麦克风 · 16 kHz · 16-bit · 单声道 · I2S
- 固件：`STREAM_MODE=1` 持续分片 · 4 s/片 · 固定增益 4×（不做 AGC 归一化）· PSRAM 缓冲 · 断网入队补传
- 传输：HTTP POST `/v1/node/audio` · base64 PCM16LE · ≈341 kbit/s/节点

### ② 边缘（wscf-node .156，CPU 推理）

- KWS：sherpa-onnx 2.0.3 · **Zipformer streaming** · WenetSpeech **3.3M** · chunk-16/left-64 · 248 条拼音词表 · `keywords_threshold=0.25``keywords_score=1.0`
- AED：**PANNs CNN14**（AudioSet 527 类 → 4 类：scream/impact/glass_break/metal_scrape）· 327 MB · 4 s 片段 ≈295 ms · `min_conf=0.5`
- 人声门控：AudioSet `Speech` 类概率当 VAD（≥0.30）+ 静音能量预筛
- 音频：16 kHz 单声道 · 每节点 2 s 尾部重叠窗 · KWS 跨窗去重 3 s
- 工程：ONNX Runtime CPU · 有界队列 · AES-256-GCM 加密缓存 · outbox 补发

### ③ 中心判断（xb .142，RTX 5060 8 GB）

- 服务：FastAPI + uvicorn · **LangGraph** 三节点状态图 · SQLite 过渡写库（P4 移除）· systemd
- ASR/情绪：在 .156 边缘完成（SenseVoice + 个人基线偏离），事件带 `text`/`emotion`，中心优先使用
- 回退：事件缺 text/emotion 时，.142 本地 ASR/基线兜底
- 黑话：**bge-m3** embedding + **FAISS** 内积索引 · 15 条探针词
- 词表：77 条硬信号词（危险表述）+ **233 条两级词表**（177 条 L1 / 56 条 L2 / 15 条黑话探针）
- 语义：vLLM + **Qwen2.5-7B-Instruct-AWQ** · 三个 persona（语义/感知/反误报）· 输出 support/oppose/abstain + conf + risk_dir + context_type

### ④ 分级与推送

- 计分：L1 词 **10 分** / L2 词 **5 分** / 负面情绪 **2 分** · 300 s 同节点窗口 · **≥10 分推送**
- 规则：硬信号（显式危险词）直通 **L1**（按键/防拆传感器已删除）；强声学事件只到 **L2**；2 票以上语义支持兜底 **L2**
- 分级：**L1** 立即推送（值班民警 900003）+ 大屏红卡 + 签收；**L2** 留档不推；**L3** 仅负面情绪留档，满 5 次升 L1
- 通道：WebSocket `/v1/push/stream` · 设备 token（永不过期）· JWT 8 h（看板）· `X-Service-Token` 旁路（演示 APK）
- 终端：Android（Kotlin + OkHttp WS + 前台服务 + 通知栏签收）· 三栏大屏（FastAPI 内联 HTML+JS）· Streamlit 看板

### ⑤ 关键数字（对外口径）

| 项 | 值 |
|---|---|
| KWS 词表 | 248 条（两级词表 177 L1 + 56 L2，另 15 条黑话探针不计分） |
| 边缘识别时延 | KWS ≈5 片/s/核；AED 4 s 片段 ≈295 ms |
| 单节点上行 | 4 s 分片 ≈341 kbit/s，24 h ≈3.7 GB |
| 端到端时延 | 开口 → 边缘 0.3 s → 判断机 .142 1.2 s → L1 推送约 **6~8 s**（不含人工签收） |
| 模型资产 | KWS 3.3 MB · PANNs 327 MB · SenseVoice-Small · emotion2vec · bge-m3 · Qwen2.5-7B-AWQ（8 GB 显存） |

---

## 口播版（30 秒）

> 声音先到边缘（.156），用 sherpa-onnx 的 Zipformer 关键词模型把「救命」「杀人了」这类词听出来，
> 同时用 PANNs 判尖叫、撞击、玻璃破碎；边缘只做三件事：命中就报、有人声也报、静音丢掉。
> 中心再把整句转成文字，算情绪、查黑话、扫两张词表；影视、转述、否定语境会自动降级。
> 最后三个审核员交叉投票，确定在不在现场，再分三级：L1 立刻推给值班民警并签收，L2 留档，
> L3 只记录负面情绪，满五次升 L1。
