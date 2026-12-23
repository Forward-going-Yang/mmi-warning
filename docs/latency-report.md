# 转写链路时延报告（打点 / 实测方法 / 断句参数实验）

> 范围：中心 ASR + 边缘音频接入链路的**可观测性**与**提速参数**。
> 基线：git master `725f2eb` / SVN r161（2026-12-08），8501/8502 已上线。
> 边界：本文只给链路拆解、打点开关、实测方法与参数建议；**不编造实测数字**。
> 真实 P50/P95 一律以 `scripts/bench_latency.py` 在 .142（可访问 .156 PostgreSQL）上跑出的结果为准。
> 本次改动不改板子固件、不重启服务、不部署；默认配置行为不变。

---

## 0. 先纠正一个基线事实：当前断句静音默认是 5.0 s，不是 3 s

任务书写的是"断句静音 3 s 改成可配置"，但代码现状（`git show 1d17d3d` 起）是：

- `edge/config.py` → `ingest.utterance_silence_s: float = 5.0`（连续安静 5 s 收尾）。
- `edge/utterance.py` → `UtteranceParams.silence_s = 5.0`（由上面的配置组装）。
- 该参数**本来就可配置**（YAML 键 `ingest.utterance_silence_s`，校验范围 0.5~30 s），
  只是此前没有在示例配置/文档里给出低延迟档位。
- `.deploy/edge-156.yaml`、`.deploy/edge-test.yaml` 均未显式写该键，线上实际吃默认 5.0 s。

因此本次按"**默认不动线上**"处理：默认仍为 5.0 s，新增低延迟预设开关与调参说明，
并把 3 s / 2 s / 1.5 s 的收益与代价写成可执行的实验方案（见 §4）。

---

## 1. 链路拆解（音频片到达 → 转写入库 → 慢路径）

节点是**连续 4 s 分片**上传（固件 `CHUNK_MS=4000`），边缘按"连续语音合并"把分片拼成整句，
再用 KWS/AED/缓存/Reporter 处理；中心收到事件后转写落库，判级 v3 再走快/慢路径。

| # | 环节 | 代码位置 | 关键配置 | 时延构成 |
|---|------|----------|----------|----------|
| 1 | 板端 4 s 分片上传 | `firmware/xiao_esp32s3_sense/xiao_esp32s3_sense.ino` | `CHUNK_MS=4000` | 分片边界等待 0~4 s（均值约 2 s） |
| 2 | 音频片到达边缘 | `edge/ingest_server.py` `_run_locked` | `ingest.serialize`（默认串行） | 解码 + 排队 + 缓冲 |
| 3 | VAD 断句（整句收尾） | `edge/utterance.py`（参数见 `edge/config.py`） | `ingest.utterance_silence_s`（默认 5.0 s） | **静音门限 + 分片边界残差** |
| 4 | 边缘识别/落盘/上报 | `edge/main.py` `handle_segment`（由 ingest 调用） | KWS/AED/ASR/缓存开关 | 4 s 片边缘识别约 0.3 s（`docs/three-acts.md` 实测口径）；边缘 ASR 默认关闭 |
| 5 | 事件上报中心 | `edge/reporter.py` | `reporter.timeout_s/retries` | HTTP 上报 + 重试/补发 |
| 6 | 中心事件入库 | `app/main.py` `_process_event` → `db.insert_event` | — | 事件写 events 表 |
| 7 | 中心 ASR（边缘没带 text 时） | `app/pipeline.py` `_prepare` | `asr.enabled/model_dir` | SenseVoice CPU 转写（以 `center_asr_end.asr_ms` 实测为准） |
| 8 | 转写入库 | `app/pipeline.py` `_run_context` → `db.add_transcript` | — | transcripts 表写入 |
| 9 | 慢路径调度/上下文审查 | `app/pipeline.py` `_schedule_context_finalize` / `_finalize_context` | `grading.context_window_s=60`、`context_cooldown_s=45` | 最坏等满 60 s 窗口 + 一次上下文 LLM |

两个容易混淆的点：

1. **`core.transcripts.ts` 不是 ASR 完成时间**，它等于事件 `ts`（句子时间戳）；
   ASR 完成/落库时间看 `core.transcripts.created_at`。bench 已按这个口径拆成三段。
2. **慢路径是判级时延，不是转写时延**。转写快路径（实时消息）不等慢路径；
   慢路径只在候选句上排队到窗口结束，默认窗口 60 s。若产品要求"告警更快"，
   应单独评估缩小 `context_window_s`，本任务只打点、不改判级逻辑。

---

## 2. 打点开关与字段（本次新增，默认关）

### 2.1 开关

| 进程 | 开关 | 说明 |
|------|------|------|
| 边缘 ingest / 边缘 ASR | `edge.yaml` 的 `log.latency_trace: true` | 改配置后需重启 `wscf-edge-ingest`（本次不重启） |
| 边缘 ingest / 边缘 ASR | 环境变量 `WSCF_LATENCY_TRACE=1` | 优先级高于 YAML；可临时排查 |
| 中心 wscf-api | 环境变量 `WSCF_LATENCY_TRACE=1` | 中心侧不改 `app/config.py`，只认环境变量；需重启进程才生效 |

关闭时**不产生任何新日志**；打开后只输出 INFO 级 `LATENCY stage=... k=v ...` 单行日志。
所有字段都是计数/毫秒/节点名/事件 id，**不打印音频内容，也不打印转写文本**（最多给字符数）。

### 2.2 打点阶段（stage）一览

| stage | 位置 | 主要字段 | 回答的问题 |
|-------|------|----------|------------|
| `edge_chunk_arrive` | ingest `_run_locked` | node/phase/chunk_ms/ts/lag_ms/merge | 分片何时到边缘？相对板端 ts 滞后多少？ |
| `edge_vad_end` | ingest `_handle_utterance` / `_sweep_utterances` / `_flush_all_utterances` | utterance_ms/silence_ms/start_ts/trigger_ts/end_lag_ms/truncated | 整句何时收尾？距理论句尾还差多久？ |
| `edge_asr_start` / `edge_asr_end` / `edge_asr_error` | `edge/asr.py` | audio_ms/infer_ms/lock_wait_ms/total_ms/chars/ok | 边缘 ASR 是否成为瓶颈？（默认 ASR 关闭，无输出） |
| `edge_recognize_done` | ingest `_handle_inner` | audio_ms/recognize_ms/kws/aed/events/reported/action | KWS/AED/缓存/上报整段耗时 |
| `center_pipeline_start` | pipeline `_run_context` | node/event_id/audio_ms/lag_ms | 中心 pipeline 起点相对句子 ts 的滞后（此时事件已入库；跨机时钟，仅看趋势） |
| `center_asr_start` / `center_asr_end` / `center_asr_error` | pipeline `_prepare` | audio_ms/asr_ms/chars/ok | 中心 ASR 单次耗时 |
| `center_transcript_ready` | pipeline `_prepare` | source（provided_text/edge_text/center_asr/trigger_fallback）/chars | 本次转写来自哪条路径 |
| `center_prepare_done` | pipeline `_run_context` | prepare_ms/chars | 快路径准备段耗时 |
| `center_transcript_insert` | pipeline `_run_context` | insert_ms/event_lag_ms/fast_path_ms/chars | ASR 完到 transcripts 入库的耗时 |
| `legacy_transcript_insert` | pipeline `_node_vote_grade`（旧 per_utterance demo 分支） | insert_ms/event_lag_ms/chars | 旧路径转写落库耗时 |
| `fast_path_done` | pipeline `_run_context` | total_ms/candidate/hard/immediate/chars | 快路径整体耗时 |
| `slow_path_schedule` / `slow_path_schedule_skip` | pipeline `_schedule_context_finalize` | session/delay_s/window_ms | 慢路径何时被安排、延迟多久 |
| `slow_path_start` / `slow_path_done` / `slow_path_skip` | pipeline `_finalize_context` | session/candidates/processed/elapsed_ms | 慢路径窗口到点后的处理耗时 |
| `slow_path_review` | pipeline `_finalize_candidate` | session/node/review_ms/available/semantic | 慢路径上下文 LLM 单次耗时 |

示例（格式示意，不是实测值）：

```
LATENCY stage=edge_chunk_arrive chunk_ms=4000 lag_ms=132 merge=True node=cell-07-bed-01 phase=primary ts=...
LATENCY stage=edge_vad_end utterance_ms=6420 silence_ms=5000 start_ts=... trigger_ts=... end_lag_ms=1870 truncated=0 node=...
LATENCY stage=center_asr_start audio_ms=6420 event_id=... node=cell-07-bed-01
LATENCY stage=center_asr_end asr_ms=... chars=12 ok=1 node=cell-07-bed-01 audio_ms=6420
LATENCY stage=center_pipeline_start lag_ms=... audio_ms=... node=...
LATENCY stage=center_transcript_insert insert_ms=... event_lag_ms=... fast_path_ms=... chars=12 node=...
LATENCY stage=slow_path_schedule delay_s=52.4 window_ms=60000 session=cell-07-bed-01
```

---

## 3. 实测方法（不依赖重启服务）

### 3.1 数据库口径（推荐，只读，随时可跑）

`scripts/bench_latency.py` 直接读 `core.transcripts` + `core.events`，给出三段 P50/P95：

- `端到端 events.ts -> transcripts.created_at`：从句子时间戳到转写入库（含边缘+网络+中心 ASR）；
- `中心段 events.created_at -> transcripts.created_at`：事件入库到转写入库，**纯中心服务器时钟，优化前后可直接对比**；
- `边缘段 events.ts -> events.created_at`：边缘/板端到中心入库，含网络与跨机时钟偏差。

运行位置：.142（可访问 .156 的 PostgreSQL），用带 `psycopg` 的 Python 环境：

```bash
# 推荐：显式 DSN
.venv-portal/bin/python scripts/bench_latency.py \
  --dsn 'postgresql://wscf:***@192.168.1.156:5432/wscf_portal' --limit 200

# 或复用中心 config.yaml（db.backend=postgres + db.dsn）
python scripts/bench_latency.py --config /home/xb/wscf/config.yaml --limit 200

# 只看最近 30 分钟，并加测慢路径线索落库时延
python scripts/bench_latency.py --dsn ... --since-min 30 --with-slow-path

# 机器可读（CI/报告引用；不含转写文本）
python scripts/bench_latency.py --dsn ... --json
```

脚本行为约定：

- **只读**：只 SELECT，不写表、不改配置、不重启服务；对线上没有副作用。
- 无 PG / 无 psycopg / 连不上时**明确报错并以非 0 退出**（分别提示 `--dsn`、安装 `psycopg`、检查 .156 网络与权限），不会静默输出空表。
- 样本 = 最近 N 条 `core.transcripts`（按 `id` 倒序）；关联 `core.events` 时优先同 node+同 ts，找不到再回退"同 node 最近一条更早事件"，输出里分别给出 `精确匹配 / 最近事件回退 / 无对应事件` 计数。回退样本越多，端到端数字越不可信，需先修数据链路。
- 百分位为**线性插值**（与 `numpy.percentile` 默认口径一致）；样本过少时 P95 没有统计意义（建议单臂 ≥ 100 条转写再做结论）。
- 包含空转写行（`text=''`）的耗时：它们同样占一次入库，若只想看有效转写，可在 SQL/后续版本按 `text <> ''` 过滤。

**时钟口径**：`events.ts` 是板端/边缘时间戳，跨机相减必须 NTP 同步；否则用"中心段"做优化前后对比，或只比较同一台机器上的相对变化。

### 3.2 日志口径（需要临时打开打点开关，本次不重启）

- 边缘：`journalctl -u wscf-edge-ingest -f | grep 'LATENCY stage=e' `，
  重点看 `edge_chunk_arrive.lag_ms`、`edge_vad_end.end_lag_ms`、`edge_recognize_done.recognize_ms`。
- 中心：`journalctl -u wscf-api -f | grep 'LATENCY stage=' `，
  重点看 `center_asr_end.asr_ms`、`center_transcript_insert.fast_path_ms`、`slow_path_schedule.delay_s`。
- 汇总示例（把日志里的数值列拿出来算 P50/P95）：

```bash
journalctl -u wscf-api --since '1 hour ago' | grep 'stage=center_asr_end' \
  | sed -n 's/.*asr_ms=\([0-9.]*\).*/\1/p' | sort -n | awk '{a[NR]=$1} END{print "n="NR, "P50="a[int(NR*.5)], "P95="a[int(NR*.95)]}'
```

### 3.3 A/B 实验步骤（边缘断句参数）

1. 记录基线：先跑 `bench_latency.py --limit 300`，留存 JSON；
2. 只改边缘 `edge.yaml`（见 §4.2），重启 **边缘 ingest 服务**（不影响中心 8501/8502）；
3. 稳定运行后（建议 ≥ 100 条转写、覆盖不同说话人/时段）再跑一次同参数 bench；
4. 对比"中心段 P50/P95"（不受跨机时钟影响）与"转写条数/分钟、平均整句时长、切句比例"；
5. 回滚：把 `utterance_silence_s` 改回 5.0（或 `low_latency_utterance: false`）重启边缘 ingest。

---

## 4. 断句静音参数实验：3 s vs 2 s vs 1.5 s

### 4.1 机制：句尾时延 = 静音门限 + 分片边界残差 + 处理

节点按 4 s 分片上传，边缘拿到分片后逐 30 ms 帧喂 VAD。**句子收尾只能在"包含足够静音的那一片"到达之后才被判定**，所以：

```
句尾判定延迟 ≈ silence_s + residual，residual ∈ [0, chunk_s)，均匀到达假设下均值 ≈ chunk_s/2
（chunk_s = 4 s 时 residual 均值 ≈ 2 s；chunk_s = 2 s 时 ≈ 1 s）
```

按这个机制（**推算，不是实测**），相对当前 5.0 s 的预期收益：

| 断句静音 | 4 s 分片下句尾判定（推算，均值） | 相对 5 s 的收益 | 主要代价/风险 |
|----------|-----------------------------------|------------------|----------------|
| 5.0 s（现状） | ≈ 5 + 2 = 7 s | — | 长停顿安全，切句少 |
| 3.0 s | ≈ 3 + 2 = 5 s | **≈ 2 s** | 说话人 2~3 s 的思考停顿可能被切成两句；转写条数变多 |
| 2.0 s | ≈ 2 + 2 = 4 s | **≈ 3 s** | 自然停顿更易切句；短句/碎片变多，可能触发 `utterance_min_s` 丢弃 |
| 1.5 s | ≈ 1.5 + 2 = 3.5 s | **≈ 3.5 s** | 激进：正常换气/思考停顿就可能切句；上下句语境被拆散，影响慢路径判级 |

注意：

- 这里的收益只作用于**句尾判定**（VAD end），不改变边缘 KWS/AED 单句识别耗时，也不改变中心 ASR 单条耗时。
- 门槛越短，"每句话"越短 → ASR 调用次数、transcripts 行数、慢路径候选句数都会上升；GPU/CPU 与 PG 写放大要一并看。
- 判级 v3 的慢路径依赖"前 N 句/后 N 句"上下文（`context_prev/context_next`）。切句过碎会削弱上下文，
  可能出现"单句看起来没风险、连起来才有风险"的漏报，因此**不建议为了 1~2 s 把断句切到 1.5 s 以下**。

### 4.2 怎么配（默认不改线上）

保守实验（只改静音门限，行为可预期）：

```yaml
# edge.yaml
ingest:
  utterance_silence_s: 3.0   # 实验中；线上回滚改回 5.0
```

低延迟预设（一键切换，便于 A/B 与回滚）：

```yaml
# edge.yaml
ingest:
  low_latency_utterance: true          # 默认 false = 线上行为不变
  utterance_silence_low_latency_s: 2.0 # 预设目标值，建议 2.0，勿低于 1.0
```

打开打点（边缘，需重启 ingest 才生效）：

```yaml
# edge.yaml
log:
  latency_trace: true
```

> 代码在加载配置时会校验预设值范围（0.5~10 s），并在有效断句门限 < 2.0 s 时打 WARNING，
> 提示"自然停顿可能被切成多句、句尾仍受 4 s 分片边界限制、建议配合固件 2 s 分片"。

### 4.3 建议

1. **第一步先试 3.0 s**：收益约 2 s，切句风险相对可控，是最稳的一档。
2. **第二步目标是 2.0 s**，但建议与固件 2 s 分片一起上（见 §5）；单独把静音降到 2.0 s 只能拿到约 3 s，
   且切句风险明显高于 3.0 s。
3. **1.5 s 不作为推荐默认值**：只有在固件 2 s 分片 + 实测切句率可接受 + `utterance_min_s` 调过（如 0.8~1.0 s）
   的前提下，作为"极限时延"实验档；否则优先用 2.0~3.0 s。

---

## 5. 需要板子固件配合的点：4 s 分片 → 2 s 分片

当前固件（`firmware/xiao_esp32s3_sense/xiao_esp32s3_sense.ino`）：

```c
#define PRE_ROLL_MS    2000
#define POST_ROLL_MS   2000
#define PRIMARY_MS     (PRE_ROLL_MS + POST_ROLL_MS)   // 4 秒首传
#define CHUNK_MS       4000                            // 连续流每 4 秒一片
#define CHUNK_SAMPLES  (SAMPLE_RATE * CHUNK_MS / 1000)
```

改为 2 s 分片（`CHUNK_MS 2000`，`CHUNK_SAMPLES` 随之减半）能拿到的收益：

- 边缘 VAD 的"分片边界残差"均值从约 2 s 降到约 1 s → 同样静音门限下句尾判定再快约 1 s；
  配合 2.0 s 静音，句尾判定约 3 s（相对现状 ≈ 7 s，推算收益约 4 s）。
- 上行请求数翻倍（每 2 s 一个请求），总字节数基本不变；边缘解码/加锁次数增加，需要压测确认 CPU 与 ingest 吞吐。
- 协议字段不变（`/v1/node/audio` 的 `phase/ts/audio_b64` 语义不变），边缘 `UtteranceBuffer` 对任意分片长度都成立，
  所以**固件与边缘可以分两次灰度，不需要同时上线**。

需要固件侧确认/改动的点（本次不改固件，交给固件负责人评估）：

1. `CHUNK_MS` / `CHUNK_SAMPLES` 改 2000，并确认环形缓冲与 `MAX_CLIP_MS` 逻辑不受影响；
2. 上行 HTTP 请求频率翻倍后的重试/退避（3 次 × 1 s）与网络抖动余量；
3. 保持 `ts` 语义为"分片结束时刻"（边缘 `UtteranceBuffer` 用它回推时间轴，语义变化会影响事件 ts）；
4. 板端 VAD/增益等其余参数不动，避免一次改两个变量导致 A/B 不可归因。

---

## 6. 预期收益汇总（假设，需 bench 验证）

| 措施 | 估算收益（机制推算） | 风险/成本 | 是否需要重启 |
|------|----------------------|-----------|--------------|
| 静音 5.0 → 3.0 s | 句尾判定约 -2 s | 少量切句；转写条数上升 | 边缘 ingest |
| 静音 5.0 → 2.0 s | 句尾判定约 -3 s | 切句风险中；建议配 2 s 分片 | 边缘 ingest |
| 静音 → 1.5 s | 句尾判定约 -3.5 s | 切句风险高；上下文碎片化 | 边缘 ingest |
| 固件 4 s → 2 s 分片 | 再 -1 s（残差均值 2 s→1 s） | 请求数 ×2；边缘 CPU/吞吐需压测 | 固件 + 边缘灰度 |
| 打开 `WSCF_LATENCY_TRACE` | 不改变时延，只让数字可见 | 日志量增加；默认关 | 对应服务 |

**最终结论以 `scripts/bench_latency.py` 实测 P50/P95 为准**：建议先打开只读 bench（无需重启）建立基线，
再按 §3.3 做 3.0 s → 2.0 s 的两轮 A/B；每轮记录端到端/中心段 P50/P95、转写条数/分钟、平均整句时长与切句比例。

---

## 7. 本次改动清单（便于评审）

| 文件 | 改动 |
|------|------|
| `edge/asr.py` | `AsrConfig.latency_trace`；`latency_trace_env()/latency_trace_enabled()`；`edge_asr_start/end/error` 打点（毫秒/字符数，不含音频/文本） |
| `edge/config.py` | `log.latency_trace`；`ingest.low_latency_utterance`、`ingest.utterance_silence_low_latency_s`；断句静音注释与 <2.0 s WARNING；环境变量优先级与开关传播 |
| `edge/ingest_server.py` | `edge_chunk_arrive` / `edge_vad_end`（含断流 flush/退出 flush）/ `edge_recognize_done` 打点；启动日志打印打点开关与低延迟预设 |
| `app/pipeline.py` | `center_pipeline_start/center_prepare_done/center_asr_*/center_transcript_ready/center_transcript_insert/legacy_transcript_insert/fast_path_done/slow_path_*` 打点；只加日志，不改判级逻辑 |
| `scripts/bench_latency.py` | 新建只读 PG 统计脚本（三段 P50/P95、覆盖率、可选慢路径） |
| `docs/latency-report.md` | 本文 |

未改动：板子固件、systemd 服务、部署脚本、`app/config.py`、`edge.yaml.example`（示例配置的调参说明见本文 §4.2）。

## 2026-12-08 实测（.156，最近 120 条转写）

命令：scripts/bench_latency.py --dsn ... --limit 120

| 段 | P50 | P95 | 说明 |
|---|---|---|---|
| 中心段 events.created_at → transcripts.created_at | 156ms | 4.0s | 同机时钟，可信；P95 主要受批量/排队影响 |
| 边缘段 events.ts → events.created_at | 197s | 279s | 不可信：板端/边缘时钟未与中心 NTP 同步（出现负值） |
| 端到端 | 197s | 279s | 同上，跨机时钟偏移，只用于看趋势 |

结论：中心处理本身很快（P50 156ms）；用户感知的慢主要在边缘断句/分片/上传与大屏轮询，不是中心判级。需要先做 NTP 对齐，再开 WSCF_LATENCY_TRACE=1 看 edge_chunk_arrive→edge_vad_end→edge_recognize_done。


## 10:22 诊断修正（以 docs/latency-diagnosis-2026-12-08.md 为准）

- .156 已启用 systemd-timesyncd（之前 NTP inactive），两端偏差约 -2.2s 已消除；此前负值/197s 端到端是跨机钟差+历史混合样本，不作当前时延。
- 线上 edge.yaml 实际 utterance_silence_s 已是 **3.0s**（不是 5.0）；4s 分片不变。
- **主因不是静音，而是板端→边缘上行排队**：4s 分片实际间隔 4.15~4.18s，按 2.2~2.6s/分钟累积；8 分钟会话约 20s，长会话可达 300s。
- 中心段稳定 119~408ms；下一步应优先"上行保供"（关 WiFi sleep、队列计数、chunk_seq、去 base64），再评估 2s 分片。
