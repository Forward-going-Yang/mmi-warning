# 接口契约

状态：已定稿 | 版本：1.1 | 更新：2026-11-28 | 责任人：后端组

相关文档：[architecture.md](architecture.md) · [data-model.md](data-model.md) · [adr/0004](adr/0004-middleware-slimming.md)

本文件是全系统唯一接口权威来源。所有模块的输入输出必须与此一致；变更需走版本号递增。

## 0. 在线查看与自测（FastAPI 自带）

中心服务启动后直接打开：

| 地址 | 内容 |
|---|---|
| `http://192.168.1.142:8080/docs` | **Swagger UI**：所有接口可展开、可直接发请求 |
| `http://192.168.1.142:8080/redoc` | ReDoc：只读文档版 |
| `http://192.168.1.142:8080/openapi.json` | OpenAPI 3.1 描述（可给客户端生成代码） |
| `http://192.168.1.142:8080/` | 服务标识：`{service, version, docs}` |

命令行列出全部接口：

```bash
curl -s http://192.168.1.142:8080/openapi.json | python3 -c \
  "import sys,json;d=json.load(sys.stdin)['paths'];[print(m.upper(),p) for p in sorted(d) for m in d[p]]"
```

当前规模：**24 个路径 / 28 个 HTTP 操作**（含根路径提示），另有 1 个 WebSocket `/v1/push/stream`（不在 OpenAPI 中）。

## 1. 版本策略

| 项 | 规则 |
|---|---|
| 路径版本 | `/v1/` 前缀 |
| 兼容性 | 新增字段为兼容变更，删除或改语义为破坏性变更，须升 `/v2/` |
| 客户端要求 | 忽略未知字段 |
| 编码 | UTF-8，`application/json` |
| 时间 | Unix 毫秒时间戳，整数 |

## 2. 通用响应结构

```json
{
  "ok": true,
  "data": {},
  "error": null
}
```

失败时：

```json
{
  "ok": false,
  "data": null,
  "error": { "code": "E_INVALID_PAYLOAD", "message": "missing field: ts" }
}
```

## 3. 边缘 -> 中心：事件上报

### 3.0 节点 -> 边缘（边缘 ingest 服务）

节点侧不做识别，只负责能量门限判断：越限后把片段经 HTTP 上传到边缘；边缘收到后复用
§3.1 的完整链路（KWS/AED 识别 -> 加密缓存 -> 上报中心），并当场把本次识别结果返回给节点。
实现见 `edge/ingest_server.py`，默认监听 `0.0.0.0:8765`。不做鉴权（内网 MVP），
按 `edge.yaml` 的 `ingest.allow_cidrs` 校验来源 IP（默认 `127.0.0.1/32` 与 `192.168.1.0/24`）。

#### 3.0.1 `POST /v1/node/audio`

请求体（JSON，UTF-8，上限 `ingest.max_bytes`，默认 4 MiB）：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `node_id` | string | 是 | 节点编号，写入事件 `node_id` 与 `meta.source=node:<node_id>` |
| `ts` | int64 | 否 | 片段触发时刻（Unix 毫秒）；缺省取边缘服务器当前时间 |
| `energy_db` | float | 否 | 节点侧 RMS dBFS；缺省由边缘对上传音频实测 |
| `sample_rate` | int | 是 | 必须为 `16000` |
| `channels` | int | 是 | 必须为 `1` |
| `audio_b64` | string | 是 | WAV（16-bit PCM）或原始 PCM16LE 的 base64 |
| `audio_format` | string | 否 | `wav`（默认）或 `pcm_s16le` |
| `meta` | object | 否 | 透传到事件 `meta`（不覆盖边缘已有键，如 `source`/`edge_version`） |
| `phase` | string | 否 | `primary`（默认，首传）或 `extended`（续传） |
| `request_id` | string | 续传必填 | 首传响应里下发的续传会话号 |

响应 `200`：

| 字段 | 类型 | 说明 |
|---|---|---|
| `accepted` | bool | 恒为 `true`，表示片段已进入边缘链路 |
| `node_id` | string | 回显请求的节点编号 |
| `segments` | int | 本次处理的片段数（逐请求恒为 1） |
| `events` | int | 本次是否产出事件（0 或 1；无 KWS/AED 命中时为 0，仅加密留档） |
| `kws` | array | 本次 KWS 命中，字段同 §3.3 |
| `aed` | array | 本次 AED 命中，字段同 §3.4 |
| `reported` | int | 本次事件是否成功上报中心（0 或 1；失败会进加密 outbox） |
| `reporter_error` | string \| null | 未上报原因；成功或本次无事件时为 null |
| `phase` | string | 回显阶段（`primary` / `extended`） |
| `primary_s` | float | 首传片段秒数 |
| `need_extended` | bool | 仅首传命中时出现：边缘请求节点续传剩余音频 |
| `request_id` | string | 仅 `need_extended=true` 时出现：续传会话号 |
| `max_extended_s` | float | 首段+续传合并后的上限（默认 60 秒） |
| `total_s` | float | 仅续传响应：合并后的总时长 |
| `truncated` | bool | 仅续传响应：合并后是否触达上限被截断 |

#### 两级回传协议（省带宽的关键）

```text
节点                                   边缘
 |-- phase=primary（4 秒，前2+后2）----->|  识别 KWS/AED
 |<-- need_extended + request_id --------|  命中才要求续传（未命中到此结束，只花 4 秒）
 |-- phase=extended + request_id ------->|  拼接首段，合并后一次识别与上报（≤60 秒）
```

| 情况 | 节点上传量 |
|---|---|
| 未命中（多数触发） | **4 秒** |
| 命中且需要更多上下文 | 4 秒 + 续传（合计 ≤ 60 秒） |

服务端行为：

1. 首传命中后**先不上报**，挂起会话等续传；合并后上报**一条**事件（音频为合并片段）。
2. 续传超时（默认 8 秒，`ingest.continuation_ttl_s`）未到达时，用首段补报，**不丢事件**。
3. 续传会话不存在或已过期 → `410 E_UNKNOWN_REQUEST`。

示例响应：

~~~json
{
  "ok": true,
  "data": {
    "accepted": true,
    "node_id": "cell-07-bed-01",
    "segments": 1,
    "events": 1,
    "kws": [
      { "word": "救命", "conf": 0.8, "offset_ms": 1160 },
      { "word": "别打了", "conf": 0.8, "offset_ms": 2580 }
    ],
    "aed": [{ "event": "impact", "conf": 0.72 }],
    "reported": 1,
    "reporter_error": null
  },
  "error": null
}
~~~

#### 3.0.2 `GET /health`

~~~json
{ "ok": true, "data": { "status": "ok", "uptime_s": 42, "segments": 7, "events": 3 }, "error": null }
~~~

- `segments` / `events` 为 ingest 进程启动以来的累计值，可用于确认请求确实进入了识别链路。

#### 3.0.3 curl 示例

~~~bash
# 0) 边缘侧健康检查
curl -s http://192.168.1.156:8765/health

# 1) 直接发一段 wav（必须 16 kHz 单声道 16-bit）
# 6.4 s 音频的 base64 约 273 KB，放命令行会触发 E2BIG，先写文件再 --data-binary
/usr/bin/python3 - <<'PY'
import base64, json
raw = open('demo-inputs/audio/demo-anomaly.wav', 'rb').read()
payload = {
    "node_id": "cell-07-bed-01",
    "sample_rate": 16000,
    "channels": 1,
    "audio_format": "wav",
    "audio_b64": base64.b64encode(raw).decode("ascii"),
    "meta": {"room": "cell-07"},
}
json.dump(payload, open('/tmp/node-audio.json', 'w', encoding='utf-8'), ensure_ascii=False)
PY
curl -s -X POST http://192.168.1.156:8765/v1/node/audio \
  -H 'Content-Type: application/json' \
  --data-binary @/tmp/node-audio.json

# 2) 用模拟节点脚本（推荐，含能量门限、命中表格与耗时）
python3 scripts/simulate_node.py --file demo-inputs/audio/demo-anomaly.wav \
  --edge http://127.0.0.1:8765 --node cell-07-bed-01 --box BOX01
~~~

#### 3.0.4 错误码

| 码 | HTTP | 含义 |
|---|---|---|
| `E_INVALID_PAYLOAD` | 400 | JSON 非法、缺字段、字段类型错误（缺 `Content-Length` 时为 411） |
| `E_BAD_AUDIO` | 400 | base64 非法、音频为空、非 16 kHz、非单声道、非 16-bit PCM |
| `E_PAYLOAD_TOO_LARGE` | 413 | 请求体超过 `ingest.max_bytes` |
| `E_FORBIDDEN` | 403 | 来源 IP 不在 `ingest.allow_cidrs` |
| `E_NOT_FOUND` | 404 | 路径不存在 |
| `E_INTERNAL` | 500 | 未分类内部错误 |

#### 3.0.5 并发与日志

- `handle_segment` 及其 KWS/AED、缓存、上报链路在同一进程内串行执行（sherpa-onnx 引擎与
  `EdgeService` 计数器非线程安全）：`ingest.serialize=true`（默认）时整个请求串行；
  `false` 时仅识别链路串行、base64/WAV 解码可并行。两种模式都不会并发进入模型。
- 每个音频请求打印一行结构化日志，便于 `tail -f ~/wscf/logs/edge-ingest.log` 现场核对：

~~~
INGEST node=cell-07-bed-01 ip=192.168.1.156 bytes=273128 elapsed_ms=1832.4 kws=2 aed=1 events=1 reported=1 status=200
~~~

- 事件字段、`box_id` 与 `clip_ref` 规则不变：`box_id` 取边缘配置 `edge.yaml`，请求里的
  `node_id` 只改事件 `node_id`；请求 `meta` 合并进事件 `meta`（边缘内部键优先）。
- 处理时延：边缘 CPU 上对 4~7 s 片段做 KWS 全片流式 + AED 多窗推理约需 3~20 s（视机型与负载），
  客户端超时应显著大于该值；`scripts/simulate_node.py` 默认 `--timeout 120`。不要按架构文档里
  0.5~1 s 的快通道口径设置 5~15 s 超时，否则客户端会先断开并在边缘日志留下“客户端提前断开”。
- `events>0` 且 `reported=0` 时看 `reporter_error`：中心不可达会写加密 outbox 待补发；
  中心 4xx 会直接丢弃（属载荷错误），需按边缘日志里的错误码排查。

### 3.1 事件结构

`POST /v1/events`

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `event_id` | string | 是 | 全局唯一，建议 `{box_id}-{ts}-{seq}` |
| `ts` | int64 | 是 | 触发时刻，Unix 毫秒 |
| `node_id` | string | 是 | 节点编号，如 `cell-07-bed-01` |
| `box_id` | string | 是 | 边缘盒编号 |
| `type` | enum | 是 | `keyword` / `acoustic` / `segment`（传感器类事件已删除） |
| `trigger` | string | 是 | 命中的词或声学类别 |
| `score` | float | 是 | 置信度，0.0 - 1.0 |
| `audio` | object | 是 | 见 3.2 |
| `kws` | array | 否 | 见 3.3 |
| `aed` | array | 否 | 见 3.4 |
| `text` | string | 否 | **边缘端已转写的整句文本**（≤2000 字，2026-12-05 新增）。中心优先使用它，缺失时才本地跑 ASR |
| `emotion` | object | 否 | **边缘端情绪基线偏离结果**，见 3.6。中心在拿不到音频时直接采用，有音频时仍可本地重算 |
| `meta` | object | 否 | 场景、阈值、增益等自由字段 |

### 3.2 audio

| 字段 | 类型 | 说明 |
|---|---|---|
| `clip_ref` | string | 音频切片引用，格式 `{box_id}/{yyyymmdd}/{hhmmss}_{seq}.wav` |
| `duration_ms` | int | 切片时长，快通道固定约 4000 |
| `energy_db` | float | 触发窗口 RMS 能量，dBFS |

### 3.3 kws[]

| 字段 | 类型 | 说明 |
|---|---|---|
| `word` | string | 命中关键词 |
| `conf` | float | 置信度 0.0 - 1.0 |
| `offset_ms` | int | 相对切片起点的偏移 |

### 3.4 aed[]

| 字段 | 类型 | 说明 |
|---|---|---|
| `event` | enum | `scream` / `impact` / `glass_break` / `metal_scrape` |
| `conf` | float | 置信度 |

### 3.5 text / emotion（边缘端推理，可选）

边缘处理器（wscf-node）开启 ASR 与情绪后，事件会额外带这两个字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `text` | string | SenseVoice 转写文本（边缘 CPU，rtf ≈0.03） |
| `emotion.usable` | bool | 基线偏离是否可用（质量门控/基线存在） |
| `emotion.reason` | string | 不可用原因 |
| `emotion.deviation` | float \| null | 偏离强度（多特征 top-3 均值，与中心同一算法） |
| `emotion.direction` | float \| null | F0 主导方向（0.5·f0_median + 0.3·f0_iqr + 0.2·rms_db_mean） |
| `emotion.label` | string | 亢奋 / 低落 / 正常 |
| `emotion.level` | enum | normal / warn / alarm / invalid |
| `emotion.top_features` | array | 偏离最大的特征及方向 |
| `emotion.emotion_detail` | object \| null | 五类倾向明细（愤怒/喜悦/悲伤/焦虑/平静） |
| `emotion.baseline_quality` | string \| null | 基线质量 |
| `emotion.baseline_sample_count` | int | 基线样本数 |
| `emotion.source` | string | 固定 `edge` |

> 中心侧：`text` 走 `_transcript_from_raw()`；`emotion` 由 `_edge_assessment_from_event()`
> 转成与本地 `baseline_assessment` 同构的结构，无音频时优先采用。

### 3.6 请求示例

```json
{
  "event_id": "BOX01-1732514046000-0001",
  "ts": 1732514046000,
  "node_id": "cell-07-bed-01",
  "box_id": "BOX01",
  "type": "keyword",
  "trigger": "救命",
  "score": 0.91,
  "audio": {
    "clip_ref": "BOX01/20261125/031406_001.wav",
    "duration_ms": 4000,
    "energy_db": -18.4
  },
  "kws": [{ "word": "救命", "conf": 0.91, "offset_ms": 1240 }],
  "aed": [{ "event": "impact", "conf": 0.72 }],
  "meta": { "room": "cell-07", "noise_floor_db": -52.0 }
}
```

响应：`201`，返回 `{ "ok": true, "data": { "accepted": true, "clue_id": "C-000123" } }`。

### 3.7 meta.acoustic_channel（边缘声学通道扩展，可选）

边缘对每个整句（4 s）估计「电话窄带 300–3400 Hz / 手机音质 / 对讲回声」，命中时在事件 `meta` 里附带。
`meta` 是契约自由字段，本扩展不改顶层结构；老中心忽略，新中心缺失即降级（见下方兼容说明）。

```json
{
  "meta": {
    "edge_version": "0.1.0",
    "acoustic_channel": {
      "schema": 1,
      "tag": "phone_call",
      "confidence": 0.9,
      "evidence": {"narrowband": 1.0, "mobile_quality": 1.0, "intercom_echo": 0.0},
      "echo_delay_s": 0.3
    }
  }
}
```

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `schema` | int | ✓ | 结构版本，当前 `1`；未知版本按「无提示」降级 |
| `tag` | enum | ✓ | 当前只有 `phone_call`（电话/对讲通道） |
| `confidence` | float | ✓ | 综合置信度 0–1（中心兼容 0–100 写法） |
| `evidence.narrowband` | float | | 300–3400 Hz 窄带证据 0–1 |
| `evidence.mobile_quality` | float | | 3.4 kHz 陡滚降/手机音质证据 0–1 |
| `evidence.intercom_echo` | float | | 对讲回声（160–640 ms 延迟副本）证据 0–1 |
| `echo_delay_s` | float | | 回声延迟（秒），回声不明显时省略 |

> 兼容与降级：字段缺失（旧边缘未升级 / 开关关闭 / 静音 / 非电话）时，中心按**纯内容判断**，
> 不报错、不阻断；`schema` 未知、`tag` 未知、`confidence` 非法同样忽略。`phone_call` 只是
> 判级侧的场景强提示，不单独定罪、不直接改级。实现与现场标定见
> [声学通道标签-实现](../plan/声学通道标签-实现-2026-12-15.md)。

## 4. 中心 REST 接口

| 方法 | 路径 | 说明 | 认证 |
|---|---|---|---|
| POST | `/v1/events` | 事件入接 | 内网白名单 |
| POST | `/v1/ingest` | 演示注入入口（文本 / 音频 / 事件），与 `/v1/events` 同构 | 内网白名单 |
| POST | `/v1/analyze` | 对指定线索重跑研判 | 内网白名单 |
| GET | `/v1/clues` | 线索列表，支持 `level`、`status`、`from`、`to`、`limit` | 内网白名单 |
| GET | `/v1/clues/{clue_id}` | 线索详情，含证据与投票 | 内网白名单 |
| POST | `/v1/clues/{clue_id}/review` | 民警复核结论回写 | 内网白名单 |
| GET | `/v1/evidence/{clip_ref}` | 取证据音频切片 | 内网白名单 |
| GET | `/v1/ledger` | 台账，支持分页与导出 | 内网白名单 |
| GET | `/v1/rules` | 当前生效的词库与阈值 | 内网白名单 |
| POST | `/v1/rules` | 下发新词库与阈值 | 管理员 |
| GET | `/v1/health` | 健康检查，含各模型就绪状态 | 无 |
| GET | `/v1/stream` | SSE 推送新线索与级别变更 | 内网白名单 |

## 5. 线索结构

`GET /v1/clues/{clue_id}` 的 `data`：

| 字段 | 类型 | 说明 |
|---|---|---|
| `clue_id` | string | 线索编号 |
| `ts` | int64 | 生成时间 |
| `node_id` | string | 关联节点 |
| `room` | string | 场景位置 |
| `risk_dir` | enum | `suicide` / `self_harm` / `assault` / `none` |
| `confidence` | enum | `high` / `medium` / `low` |
| `level` | int | 1 / 2 / 3 |
| `status` | enum | `new` / `reviewing` / `closed` / `dismissed` |
| `evidence` | array | 见 5.1 |
| `votes` | object | 见 5.2（v3 `context` 路径为空；`per_utterance` 回滚路径有三员投票） |
| `suggested_action` | string | 建议复核点，措辞必须是建议而非指令 |
| `is_conclusion` | bool | 恒为 `false` |
| `suppressed` | bool | 黑话命中但语义判断为正常语境时为 `true`：**未生成线索、不留存**；此时 `clue_id` 为 null |
| `reason` | string | 仅 `suppressed=true` 时出现，说明跳过原因 |
| `model_tag` | string | 产出该线索的模型标识 |

### 5.1 evidence[]

| 字段 | 类型 | 说明 |
|---|---|---|
| `eid` | string | 证据编号 |
| `modality` | enum | `text` / `acoustic` / `physiology` / `context` |
| `etype` | string | `keyword` / `slang` / `emotion` / `scream` / `impact` / `hr` / `prior` 等 |
| `proposition` | string | 单句自然语言断言 |
| `reliability` | float | 源头可靠性 0.0 - 1.0 |
| `raw_ref` | object | 溯源指针，见 5.3 |

### 5.2 votes

| 字段 | 类型 | 说明 |
|---|---|---|
| `reviewer_a` | object | 语义侧审核，含 `decision` / `conf` / `reason` |
| `reviewer_b` | object | 感知侧审核，同上 |
| `reviewer_c` | object | 交叉盲审，同上 |
| `round` | int | 当前审核轮次，1 - 3 |
| `objections` | array | 未消解反对票 |
| `chair_summary` | string | 主席汇总说明 |

`decision` 取值：`support` / `oppose` / `abstain`。

### 5.3 raw_ref

| 字段 | 类型 | 说明 |
|---|---|---|
| `audio_seg` | string | `{clip_ref}:{start_ms}-{end_ms}` |
| `video_seg` | string \| null | `{cam_id}/{yyyymmdd}/{hhmm}.mp4:{start_ms}-{end_ms}` |

## 6. 错误码

| 码 | HTTP | 含义 |
|---|---|---|
| `E_INVALID_PAYLOAD` | 400 | 字段缺失或类型错误 |
| `E_UNKNOWN_NODE` | 400 | 未注册节点 |
| `E_CLIP_NOT_FOUND` | 404 | 证据切片不存在或已过期 |
| `E_CLUE_NOT_FOUND` | 404 | 线索不存在 |
| `E_MODEL_NOT_READY` | 503 | LLM 或依赖模型未就绪 |
| `E_RATE_LIMITED` | 429 | 超过注入频率上限 |
| `E_INTERNAL` | 500 | 未分类内部错误 |

## 7. SSE 事件

`GET /v1/stream`，`text/event-stream`：

| event | data |
|---|---|
| `clue.created` | 完整线索 JSON |
| `clue.updated` | `{ clue_id, status, level }` |
| `alarm.triggered` | `{ clue_id, level }`，仅 L1 |
| `system.status` | `{ llm, asr, emotion, vector, edge }` 各就绪布尔 |

## 8. 边缘与中心解耦要求

1. 边缘只产出 §3.1 结构，不感知中心实现。
2. 中心只消费 §3.1 结构，不关心事件来自真实节点、录音回放或注入脚本。
3. 单机部署与两机部署的差异仅为上报地址，报文不变。
4. 演示注入器与真实节点接入共用同一入口 `/v1/ingest`。

---

## 附录 A：完整接口清单（2026-11-27 校对）

> 本附录由运行中的服务 `/openapi.json` 导出并人工校对，**与代码一致**。
> 早期本文只记录了 4 个核心接口；2026-12-08 复核：**28 个 HTTP 操作 + 1 个 WebSocket**（24 个路径，含根路径）。

### A.1 全部路径

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/` | 服务首页（健康与版本摘要） |
| GET | `/v1/health` | 健康检查：llm / asr / emotion / vector / edge / db 就绪状态 |
| POST | `/v1/events` | **接收边缘事件**（内嵌 `audio.data_b64` 时落盘并回填 `clip_ref`） |
| POST | `/v1/ingest` | **快速注入**（文本 / 音频 / 图片），用于演示与联调 |
| POST | `/v1/analyze` | 对指定线索重新研判 |
| GET | `/v1/clues` | 线索列表（`level` / `status` / `from` / `to` / `limit` / `offset`） |
| GET | `/v1/clues/{clue_id}` | 线索详情（含证据链、投票、复核） |
| POST | `/v1/clues/{clue_id}/review` | 民警复核回写 |
| GET | `/v1/evidence/{clip_ref}` | 取加密证据切片（解密后返回音频） |
| GET | `/v1/ledger` | 台账（`level` / `from` / `to` / `limit` / `offset`） |
| GET | `/v1/rules` | 读当前词库与阈值版本；含 `slang_entries`（当前生效黑话条目，内置 + 下发） |
| GET | `/v1/suppressed` | 黑话留档（命中黑话但语义正常，不计线索）；参数 `limit`/`node_id`/`since_s`，返回 `items` + `counts_by_term` |
| GET | `/v1/schedule` | 读取生效作息表（监室级 → 默认），返回 `schedule` + `source`（rule/default）+ `version` |
| POST | `/v1/schedule` | 保存作息表（热更新）；**写接口仅本机可调**，局域网 403。v3 `context` 路径时间不参与判级，作息表仅供展示与旧 `per_utterance` 路径使用 |
| POST | `/v1/rules` | 发布新词库/阈值版本（热更新）；**写接口仅本机可调**，局域网其它 IP 返回 403 |
| GET | `/v1/stream` | SSE 实时流（新线索与级别变更） |
| POST | `/v1/staff` | 新增/更新人员（角色、联系方式、在岗） |
| GET | `/v1/staff` | 人员列表（可按 `role` / `on_duty` 过滤） |
| POST | `/v1/devices/register` | App 注册设备，换取 WebSocket 推送令牌 |
| GET | `/v1/push` | 推送记录（按 `clue_id` / `status` / `level` 过滤） |
| GET | `/v1/push/pending` | 未签收推送（断线重连补偿，按 `staff_id`） |
| GET | `/v1/push/stats` | 待签收/已升级/已超时统计 + 在线连接数 |
| POST | `/v1/push/{push_id}/ack` | 签收/忽略（校验目标角色，越权返回 `E_NOT_TARGET`） |
| **WS** | `/v1/push/stream?token=` | **WebSocket 长连接推送**（token 无效 close 4401） |

### A.2 请求体模型

**EventIn（`POST /v1/events`）**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `event_id` | string | ✓ | 全局唯一，重复提交幂等 |
| `ts` | int | ✓ | 毫秒时间戳 |
| `node_id` / `box_id` | string | ✓ | 节点与边缘盒编号 |
| `type` | string | ✓ | `keyword` / `acoustic` / `segment` |
| `trigger` | string | ✓ | 触发源：`kws` / `aed` / `energy` |
| `score` | float | ✓ | 触发分数 0–1 |
| `audio` | object | ✓ | `clip_ref` / `duration_ms` / `energy_db` / `data_b64` |
| `kws` | array | | `[{word, conf, offset_ms}]` |
| `aed` | array | | `[{event, conf}]`，`event` ∈ `scream`/`impact`/`glass_break`/`metal_scrape` |
| `meta` | object | | 任意附加字段（含可选声学通道扩展 `acoustic_channel`，见 §3.7） |

**StaffIn（`POST /v1/staff`）**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `staff_id` | string | ✓ | 人员编号（唯一键，重复提交为更新） |
| `name` | string | ✓ | 姓名 |
| `role` | string | ✓ | `duty_officer` / `shift_leader` / `command_center` / `medical` / `maintenance` |
| `phone` | string | | 联系方式 |
| `on_duty` | bool | | 是否在岗（决定能否接收推送） |

**DeviceRegisterIn（`POST /v1/devices/register`）**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `staff_id` | string | ✓ | 必须是已登记人员 |
| `platform` | string | | 默认 `android` |
| `device_name` | string | | 设备名 |

返回 `{device_id, staff_id, platform, device_name, token, last_seen, created_at}`，`token` 用于 WebSocket。

**PushAckIn（`POST /v1/push/{push_id}/ack`）**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `staff_id` | string | ✓ | 签收人，须是该推送目标角色的在岗人员 |
| `action` | string | | `accept`（默认）/ `dismiss` |
| `note` | string | | 备注 |

**ReviewIn（`POST /v1/clues/{clue_id}/review`）**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `result` | string | ✓ | 复核结论 |
| `reviewed_by` | string | | 复核人 |
| `status` / `note` | string | | 状态与备注 |

**RulesIn（`POST /v1/rules`）**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `version` | string | ✓ | 版本号 |
| `kind` | string | ✓ | 词库类型（`slang` / `danger` 等） |
| `content` | object | ✓ | 词条内容 |
| `note` | string | | 备注 |
| `activate` | bool | | 是否立即启用 |

**IngestIn（`POST /v1/ingest`）**

| 字段 | 类型 | 说明 |
|---|---|---|
| `type` | string | `text` / `audio`（`image` 不接受） |
| `text` | string | `type=text` 时的文本 |
| `audio.data_b64` | string | `type=audio` 时的 base64 音频（16k 单声道） |
| `node_id` | string | 模拟节点编号 |

### A.3 WebSocket 协议（`/v1/push/stream`）

```text
连接：ws://<host>:8080/v1/push/stream?token=<设备令牌>
失败：token 无效 → 服务端 close(4401)，客户端应重新注册设备

服务端推送消息：
{
  "type": "clue.push",
  "push_id": "P-000010",
  "level": 1,
  "need_ack": true,
  "clue": {
    "clue_id": "C-000058",
    "risk_dir": "suicide",
    "confidence": "high",
    "room": null,
    "node_id": "cell-11-bed-03",
    "ts": 1795660231476,
    "summary": "疑似自杀风险，需立即复核",
    "evidence_brief": ["整句转写：「我不想活了…」", "…"]
  },
  "ack_deadline_ms": 60000
}
```

### A.4 错误码

| 错误码 | HTTP | 含义 |
|---|---|---|
| `E_INVALID_PAYLOAD` | 400 | 字段缺失/类型错误/非法枚举 |
| `E_NOT_TARGET` | 403 | 签收人不是该推送的目标角色（或非指挥中心兜底） |
| `E_PUSH_NOT_FOUND` | 404 | 推送不存在 |
| `E_CLIP_NOT_FOUND` | 404 | 证据切片不存在或已过期 |
| `E_BAD_AUDIO` | 400 | 音频格式不支持 |
| `E_FORBIDDEN` | 403 | 来源 IP 不在白名单（边缘 ingest） |

统一响应包装：

```json
{ "ok": true, "data": {...}, "error": null }
{ "ok": false, "data": null, "error": {"code": "E_...", "message": "..."} }
```

### A.4 作息表模型（`POST /v1/schedule`）

```json
{
  "default": {"lights_out": "21:00", "wake": "06:00"},
  "rooms": {
    "监室A": {"lights_out": "20:00", "wake": "06:30"}
  },
  "note": "看板更新作息表"
}
```

| 规则 | 说明 |
|---|---|
| 校验 | `lights_out` / `wake` 必须是 `HH:MM`，否则 400 `E_INVALID_PAYLOAD` |
| 生效 | 立即（流水线 10 秒缓存），存 `rules` 表 `kind=schedule`，可回滚历史版本 |
| 用途 | 展示监室作息；v3 `context` 路径时间/作息不参与打分与定级（历史 `per_utterance` 路径曾用于黑话时段判断） |
| 优先级 | 监室配置 > `default` > 内置 21:00–06:00 |

### A.5 写接口权限模型（2026-11-27 明确）

当前**只有 `/v1/rules` 做了来源校验**（仅允许回环地址）。其余写接口是**设计上就对局域网开放**的，
因为它们分别服务于边缘节点与手机客户端，不能一刀切收紧：

| 接口 | 谁会调用 | 为什么开放到局域网 | 风险 |
|---|---|---|---|
| `POST /v1/events` | 边缘盒 | 边缘在另一台机器 | 伪造事件（需在内网） |
| `POST /v1/ingest` | 演示/联调工具 | 开发机直连 | 伪造线索 |
| `POST /v1/analyze` | 运维/演示 | 便于重跑研判 | 触发额外 LLM 开销 |
| `POST /v1/clues/{id}/review` | 看板（本机） | — | 可被伪造复核记录 |
| `POST /v1/staff` | 安卓 App | 手机在局域网 | 可被任意添加/修改人员 |
| `POST /v1/devices/register` | 安卓 App | 手机在局域网 | 可注册设备拿推送令牌 |
| `POST /v1/push/{id}/ack` | 安卓 App | 手机在局域网 | 可伪造签收 |
| `POST /v1/rules` | **仅看板（本机）** | **不开放** | 仅本机可改词库 |

**当前安全基线（MVP、可信内网）**：

1. 服务只监听局域网，配合 Host 防火墙只放行 `192.168.1.0/24`
2. 词库写接口做了回环校验（默认）。如需远程开启：`server.allow_remote_rules: true` 或 `WSCF_ALLOW_REMOTE_RULES=1`
3. 人员/设备/签收接口**未做身份认证**——局域网内知道地址即可调用

**正式版必须补的**（不在 MVP 范围）：

| 项 | 建议方案 |
|---|---|
| 终端身份 | 设备注册时发 token，所有写接口校验 token（现在只有 WS 用 token） |
| 人员身份 | 签收/复核带人员口令或员工卡 |
| 传输加密 | 上 TLS（自签或内网 CA） |
| 审计 | 所有写接口记录来源 IP + 操作者（现在只记操作） |

> 若将来在前面加 Nginx 反代，`request.client.host` 会变成代理地址，回环判断需改为读取 `X-Forwarded-For` 并可信代理白名单。
