# 实时转译延迟诊断（2026-12-08，只读）

> 范围：`.142`（中心 wscf-api:8080）—`.156`（边缘 ingest:8765 + PostgreSQL）—板端（XIAO ESP32S3，192.168.1.100）— 大屏（8501/8502）。
> 基线：git master `f54e7b5` / SVN r166；8501/8502 已上线；.142 判级已重启。
> 性质：**只读诊断 + 文档**。未改配置、未重启服务、未部署、未动板子固件、未删除任何数据。
> 数据窗口：2026-12-08 08:56–09:00 现场采集（bench 生成时间 08:57:13）；库内样本 1248 条转写（约 6.6 天）。
> 本文**不含任何转写文本**，只用时间戳、计数、字符数和长度。

---

## 0. 结论（先看这 5 条）

1. **中心不是瓶颈**：中心段（events.created_at → transcripts.created_at）P50 **185.5 ms**、稳态 119–408 ms；边端已带 `text` 时中心直接跳过 ASR。
2. **当前最大延迟是「板端→边缘」上行排队**：4 s 分片实际平均 **4.15–4.18 s 到一片**（比实时慢 3.8–4.4%），排队量随会话时长线性累积，约 **2.2–2.6 s/分钟**。长会话里端到端被拖到 100 s 级，这与 bench 全库 P50 102 s / P95 277 s 的来源一致。
3. **负值 = 跨机时钟差，不是数据错误**：`.156` 的 NTP 服务是 `inactive/disabled`，比已同步的 `.142` **快约 2.20 s**；极小延迟事件的 e2e 正好落在 `-2.19 s`。
4. **`utterance_silence_s` 线上实际已是 3.0**（12-06 改的），不是报告里写的 5.0；`chunk` 确认仍是 4 s（固件 `CHUNK_MS=4000`，日志 `chunk=4.0s`）。
5. **SSE 已上线且工作正常**（中心 `/v1/stream` + portal `/api/screen/stream` + 已部署前端 EventSource；`transcript.created` 在落库后立即发布）。SSE 只省"大屏刷新延迟"（毫秒级），**无法弥补上行 20 s+ 的排队**。

一句话：**慢在板子上行/边缘排队，不在中心，也不在 SSE。**

---

## 1. 时钟偏差诊断（任务 1）

### 1.1 现场读数

| 主机 | 命令 | 结果 | 结论 |
|------|------|------|------|
| .142（中心，192.168.1.142） | `date -u` / `timedatectl` / `systemctl` | 2026-12-08T00:56:45.038Z；`System clock synchronized: yes`、`NTP service: active`；systemd-timesyncd 已连 `162.159.200.123`，Offset **-13.9 ms**，08:05:13 完成本次开机后的初始同步 | 已同步，可信 |
| .156（边缘+PG，192.168.1.156） | 同上 | 2026-12-08T00:56:47.438Z；`System clock synchronized: no`、`NTP service: inactive`；`systemd-timesyncd` **inactive 且 disabled**；无 chrony/ntp/ntpq/hwclock | **未同步**，会持续漂移 |
| 板端（192.168.1.100） | 源码/日志 | 固件 **没有 SNTP**，且**不上报 ts**（`xiao_esp32s3_sense.ino` L288-289："ts 暂不发送……省略后由边缘用收到时刻打时间戳"） | 板端时钟**不参与**链路时间戳；负值与板端无关 |

> 说明：现场两台机器都未装 chrony/ntp 工具；`.142` 用 systemd-timesyncd（可用），`.156` 的 timesyncd 被禁用（**待修**）。

### 1.2 两端真实偏差（DB 时钟互测）

在 `.142` 用 psycopg 读 `.156` 的 PG，取同一时刻的 `now()` 与本地 `time.time()`，按"中点法"消除 RTT：

```text
offset(.142 本地钟 − .156 的 PG 钟) = -2206.7 ms   (rtt 10.4 ms)
offset(.142 本地钟 − .156 的 PG 钟) = -2209.8 ms
offset(.142 本地钟 − .156 的 PG 钟) = -2201.5 ms
offset(.142 本地钟 − .156 的 PG 钟) = -2202.1 ms
```

**结论：`.142` 比 `.156` 慢约 2.20 s（等价 `.156` 快 2.20 s）**。`.142` 已 NTP 对齐外网，所以应把 `.156` 当作漂移方。

### 1.3 端到端负值怎么来的（严格推导）

链路时间戳来源（已核对代码）：

| 字段 | 生成位置 | 时钟 |
|------|----------|------|
| `events.ts` / `transcripts.ts` | 边缘 `_parse_node_request`：板端没发 ts 时 `ts_ms = now_ms()`（边缘进程到达时刻）；连续语音合并时按帧时间轴推进 | **.156 边缘钟** |
| `events.created_at` | 中心 app `db.insert_event` → `now_ms()`（`app/db.py:950`） | **.142 中心钟** |
| `transcripts.created_at` | 中心 app `db.add_transcript` → `now_ms()`（`app/db.py:839`） | **.142 中心钟** |

所以 bench 的三段里：

- `center_ms = transcripts.created_at − events.created_at` → 两端都是 .142，**同钟，可信**；
- `edge/e2e = … − events.ts` → 跨 .142/.156，**含 -2.2 s 偏移**。

一个真实"近乎零延迟"的事件，e2e 应出现约 **-2.2 s** 的负值。实测 bench 200 条中 `negative_e2e=1`，最小 **-2190 ms**；`edge_lag` 最小 **-2312 ms**；新鲜样本里 4 s 单发事件的 e2e 最小 **-2.19 s**——**与测得偏移 -2.20 s 相差 <20 ms**，一一对应。负值是时钟假象，不是丢数据/时间戳错乱。

### 1.4 那 197 s / 102 s 的大数是哪来的？

不是 200 s 的时钟差。由第 2 节的"上行排队漂移"解释：**长会话内排队按 ~4% 实时速率累积**，2.7 小时会话可累积到 300 s+；叠加今天 08:05 之前 `.142` 尚未完成本次 NTP 同步（08:05:13 才 "Initial clock synchronization"）时写入的历史行。两者混在一起，就得到全库 200 条的 P50 102 s / P95 277 s——**这不是当前单句的真实时延**。

---

## 2. 延迟拆解与真实 P50/P95（任务 2）

### 2.1 方法（只读，随时可复跑）

在 `.142`（能访问 `.156` 的 PG）：

```bash
cd /home/xb/wscf && .venv/bin/python scripts/bench_latency.py \
  --config config/config.yaml --limit 200 --json      # 08:57:13 实测
```

`bench_latency.py` 三段口径：端到端 `events.ts→transcripts.created_at`；中心段 `events.created_at→transcripts.created_at`；边缘段 `events.ts→events.created_at`。只 SELECT，不写库。本次 200 条**全部精确匹配**（matched_exact=200，无回退）。

### 2.2 三段实测（200 条，08:57）

| 段 | n | P50 | P95 | min | max | 可信度 |
|----|---|-----|-----|-----|-----|--------|
| 端到端（跨机） | 200 | **102191 ms** | **276732 ms** | -2190 ms | 317465 ms | 低：混合历史长会话 + NTP 前数据 |
| 中心段（同 .142 钟） | 200 | **185.5 ms** | **4023 ms** | 104 ms | 5069 ms | **高** |
| 边缘段（跨机） | 200 | 102073 ms | 276194 ms | -2312 ms | 316820 ms | 低：同端到端 |

> 10:22 复跑（库内新增 1 条离线补发记录，见 §5.1）：P50 103425 ms / P95 276790 ms / max **4329612 ms**（72.2 min 补发行），中心段 P50 185.5 ms / P95 4037.5 ms —— 除 max 被补发行污染外，结论不变。

中心段 P95 4.0 s 来自少数离群点（1–5 s），不是常态；稳态见 2.4。

### 2.3 时钟同步后的"新鲜样本"（n=18，08:05:13–08:48:44）

只取 `.142` 完成 NTP 同步之后创建的转写（排除了历史钟差污染）：

| 指标 | n | P50 | P95 | min | max |
|------|---|-----|-----|-----|-----|
| 端到端 e2e | 18 | **11.3 s** | **52.1 s** | -2.2 s | 52.5 s |
| 整句音频时长 | 18 | 8.2 s | 30.0 s | 4.0 s | 30.0 s |
| 音频播完→转写入库（tail，已扣 -2.2 s 钟差） | 18 | **5.3 s** | **25.3 s** | -4.0 s | 31.75 s |
| 中心段 | 18 | **195 ms** | 4464 ms | 119 ms | 5041 ms |

注：tail = (created_at − ts) − offset − duration。4 s 单发事件（per-chunk 路径）的 `ts` 语义是"片尾/到达"，其 tail 会出现负值，不能和连续整句混算；上表 P50/P95 已把两类混在一起，仅用于量级判断。**连续整句**（12–30 s）的 tail 是 **14–32 s**，且同一会话内单调变大：

| event | 音频时长 | 实测 tail | 说明 |
|-------|----------|-----------|------|
| …-0004（08:41:32 触发） | 11.0 s | 1.55 s | 会话早期 |
| …-0007（08:44:26 上报） | 12.33 s | 16.96 s | 漂移累积 |
| …-0012（08:47:44 上报） | 30.00 s | 23.28 s | 30 s 封顶 |
| …-0014（08:48:44 上报） | 22.95 s | **31.75 s** | 含 10 s 断流 flush |

### 2.4 逐环节拆解（用现有日志时间戳重建，未开打点）

以 08:39:23–08:48:31 这次真实会话的日志为例（同一台 `.156` 时钟，无跨机问题）：

| 环节 | 证据 | 量级 |
|------|------|------|
| 板端 4 s 分片 | 日志 `chunk=4.0s`、`bytes=170891/片` | — |
| 板端→边缘上行排队 | 133 片/548 s，**平均 4.15 s/片**（= 每 4 s 音频晚到 0.15 s） | **随会话线性累积** |
| 边缘解码/合并 | `INGEST elapsed_ms=10–24` | 10–24 ms |
| VAD 静音收尾 | 线上 `utterance_silence_s=3.0`；分片边界残差 0–4 s | 3 s + 0–4 s |
| 边缘识别/落盘/上报 | "处理片段"→"事件已上报"（30 s 片） | 约 2–3 s |
| 中心快路径 | 中心段稳态 | 119–408 ms |
| 中心冷启动离群 | api 多次重启后的首批事件 4–5 s；待打点确认 | 一次性 |

**漂移模型（实测拟合）**：

```text
上行排队 lag(t) ≈ 0.038~0.044 × 会话已运行秒数   （≈ 2.2–2.6 s/分钟）
单句音频播完→转写入库 tail ≈ lag(t) + 3 s(静音) + 0~4 s(分片残差) + 2~3 s(边缘处理) + 0.2 s(中心)
理论下限（上行不排队时）≈ 3 + 2 + 2.5 + 0.2 ≈ 7–8 s
```

验证：08:39:23 开始会话，08:48:44 时已运行 561 s，按 4% 应漂移约 22 s；实测该事件 tail 31.75 s（其中含 10 s 断流 flush），扣掉后 ~22 s，吻合。

**这就是为什么 bench 全库数字很大、且和"会话跑了多久"强相关**：12-06 13:14–15:57 那次 2.7 h 会话（2342 片，平均 4.18 s/片），漂移会到 300 s 级，与库内 max e2e 317 s 一致。

### 2.5 中心段细节（可信部分）

- 稳态：119–408 ms（边端已带 `text`，中心 `_prepare` 走 `provided_text`，**跳过中心 ASR**；证据：18 条新鲜事件的 `events.payload` 全部带非空 `text`）。
- 4–5 s 离群点：集中在 `.142` wscf-api 当天多次重启（08:08/08:12/08:14/08:32/08:34/08:37/08:43/08:45/08:52）后的首批事件，符合模型懒加载/冷启动；**待开 `WSCF_LATENCY_TRACE=1` 后看 `center_asr_end.asr_ms` 与 `center_prepare_done.prepare_ms` 确认**。即便按最坏 5 s 计，也不是端到端 20 s+ 的主因。

---

## 3. 边缘实际配置与 SSE 上线情况（任务 3）

### 3.1 边缘实际生效配置（`.156`，读运行中的 `/home/wscf/wscf/edge.yaml`）

```yaml
center_url: http://192.168.1.142:8080
node_id: cell-07-bed-01
asr: { enabled: true, model_dir: .../SenseVoiceSmall }   # 边端 ASR 开着，事件带 text
ingest:
  utterance_silence_s: 3.0        # 线上已是 3.0（原 5.0，2026-12-06 调整；.bak-silence3 无此行）
  enabled: true
  host: 0.0.0.0
  port: 8765
inference: { enabled: true, workers: 1 }
log: { level: INFO }              # 无 latency_trace 键
```

- 服务：`wscf-edge-ingest` **active since 08:04:48，NRestarts=0**；进程 `/proc/677/environ` **无** `WSCF_LATENCY_TRACE`；日志里 `LATENCY` 行数 = **0**（打点关闭）。
- 板端固件（仓库 f54e7b5）：`STREAM_MODE=1`、`CHUNK_MS=4000`、`CHUNK_SAMPLES=64000`；**无 SNTP、不发 ts**；`WiFi.setSleep(true)`（L244）；上传在 core0 独立任务，队列满才丢（`g_up_dropped`）；单 POST body ≈ 170891 B（JSON + base64 PCM）。
- 旁证：`edge.yaml.bak-silence3` 与线上 diff 恰为 `utterance_silence_s: 3.0` 一行 → 配置确实在 12-06 从 5.0 改到 3.0。

> 与旧文档 `docs/latency-report.md` 的差异：该文档当时写"线上默认 5.0、未显式配置"，**与 .156 现场不符**；以本文为准（3.0）。

### 3.2 SSE 上线情况（已上线，且工作正常）

| 层 | 路径/单元 | 实测 |
|----|-----------|------|
| 中心 | `.142:8080 GET /v1/stream`（`app/main.py:1363`） | 匿名 **401**（需要登录/服务 token）；portal 带 `X-Service-Token` 后 **200**；中心日志 08:55–09:00 有来自 `192.168.1.156` 的持续 200 连接 |
| Portal 大屏 | `wscf-portal-screen`（8502）`GET /api/screen/stream` | **200 `text/event-stream`**，首包 `retry: 3000` + `event: screen.changed`（`data: {"llm":true,"asr":true,...}`） |
| Portal 后台 | `wscf-portal-admin`（8501）同名路由 | **200**（同一 router 都挂） |
| 代理目标 | `portal.env`：`WSCF_CENTER_API=http://192.168.1.142:8080` | 正常，避开浏览器跨到 .142 |
| 前端 | 已部署 `/home/wscf/wscf/web-dist/screen/assets/index-B0ge3973.js` | 含 `EventSource`、`/api/screen/stream`、`screen.changed`；数据走 `GET /api/screen/state` |
| 事件源 | `app/pipeline.py:2569-2572`：`add_transcript()` 成功后立即 `bus_hook({"kind":"transcript"})`；`app/main.py:532-536` 发布 `transcript.created` | **落库即推**，显示侧只多一次推送 RTT |
| 心跳/回退 | 中心 `stream_heartbeat_s=15`；portal 代码注释：上游不可用时前端回退 **1 s 轮询** | 正常 |

**结论**：SSE 不是瓶颈，也不再是"轮询 5–15 s"的年代；大屏看到转写的延迟 ≈ 转写入库时刻 + 网络 RTT。**如果大屏还觉得慢，问题一定在上游（板端上行排队），不在 SSE。**

---

## 4. 最短路径：NTP → 打点 → 3s → 2s → 固件分片（每项收益/风险）

先给结论：**这五步里真正能大幅降低时延的是"上行保供"，而不是断句/分片**；3 s 已经做完，2 s 和 4→2 s 分片只能再抠 1–2 s，且当前上行缺口会把这点收益吃掉甚至放大。

| # | 步骤 | 现状 | 实测/推算收益 | 风险 / 成本 | 需重启 |
|---|------|------|----------------|-------------|--------|
| 1 | **NTP 对齐 .156**（`systemctl enable --now systemd-timesyncd`） | .156 未同步，比 .142 快 2.20 s | 时延 **0 ms**；消除 -2.2 s 负值，让所有打点/DB 口径可信 | 极低；不中断服务；后续需观察 timesyncd 与 .156 无 RTC 的漂移 | 否 |
| 2 | **打开打点**（edge.yaml `log.latency_trace: true`；中心 `WSCF_LATENCY_TRACE=1`） | 关（0 条 LATENCY） | 时延 **0 ms**；让"上行排队/静音残差/边缘识别/中心冷启动"分项可见 | 边缘 ingest 重启数秒（会丢当前未收尾句）；日志量增加；**注意：板端不发 ts 时 `edge_chunk_arrive.lag_ms` 只等于解码耗时，测不出上行排队，需配合板端 seq/ts** | 是（边缘；中心可选） |
| 3 | **静音 5→3 s** | **已 3.0（12-06 上线）** | 已拿到约 2 s；**无新增收益** | 切句风险已承担 | 否 |
| 4 | **静音 3→2 s** | 3.0 | 约 **-1 s**（只影响句尾判定） | 自然停顿易切句、碎片变多、`utterance_min_s` 丢弃、慢路径上下文被拆散 → 判级漏报风险 | 是（边缘） |
| 5 | **固件分片 4→2 s** | `CHUNK_MS=4000` | 分片边界残差均值 2 s→1 s，约 **-1 s**（前提：上行跟得上） | 请求数 ×2、单请求开销（新 TCP + base64）上升；当前上行已缺 4%，**可能让排队更糟**；需现场刷机 | 固件 |
| ★ | **（证据要求前置）上行保供**：关 `WiFi.setSleep`、查 RSSI/重试、去 base64（+33% 体积）、payload 加 `chunk_seq`、/status 暴露 `up_queue_waiting/up_dropped` | 4.15–4.18 s/片，缺 3.8–4.4%，每会话累积 20–300 s | **最大头：消除 20 s~300 s 的累积延迟**；做完后第 5 步的 -1 s 才有意义 | 需现场刷机 + 板子当前不在线（见 §5）；固件改动需回归 | 固件 |
| ★ | **（边缘保护）时间轴重锚**：会话内 `_next_ts_ms` 漂移超阈值时按到达时刻重锚；排队超阈值提前收尾（不等 3 s 静音） | 时间轴仅空闲 flush 才重置，会话内自由漂移 | 时间戳/e2e 不再随会话恶化（**用户感知的"晚到"仍在**，因为音频本身晚到） | 改 `edge/utterance.py` + 重启边缘；影响 ts 语义/判级会话 | 是 |

**建议执行顺序（按收益/代价）**：
`★★ 上行保供（固件，现场） → ① NTP（.156） → ② 打点 + 板端 seq → ④ 2 s（可选） → ⑤ 固件 2 s 分片（最后，且与上行修复一起灰度）`
3 s 已完成，不需要再做；单独做 2 s / 2 s 分片拿不到"质变"。

---

## 5. 现场状态与未验证项（必须知道）

1. **板子当前不在线**：08:58 与 10:22 两次从 `.156` 测 `192.168.1.100`：`ping` 100% 丢包、`/`、`/info`、`/status` 均 HTTP 000（3 s 超时）；边缘日志最后一片 **08:48:31**、最后一次断流 flush **08:48:41**。所以**无法做在线 A/B**（也读不到 `up_dropped/up_queue_waiting/RSSI`），需要现场确认板子供电/WiFi。
2. **09:00–10:20 工作站到 `.142`/`.156` 网络中断**（EHOSTUNREACH）；10:22 恢复后已复测时钟（-2.166 s，与 -2.20 s 同量级）并复跑 bench（见 §2.2 注），本文其他数字取自 08:56–09:00 的只读采集。
3. **未开 `LATENCY_TRACE`**：本文的端到端拆解是"DB 三段 + 现有日志时间戳重建"，不是打点实测。要拿到严格的分级 P50/P95，需按 §4 第 2 步打开打点后再跑 `bench_latency.py`（脚本已在，无需重启中心）。
4. **中心段 4–5 s 离群点**原因待打点确认（疑似冷启动/懒加载），不影响主结论；确认后可考虑启动预热模型。
5. 板端时钟：当前无 SNTP、且不发 ts，**不需要**为本次时延诊断去修板端 NTP；但若后续固件改为上报 `ts`，必须先加 SNTP（固件注释也这么要求，否则会被判成 1970 年）。

### 5.1 离线补发 / 脏数据（会污染 max 与 P95，解读 bench 必看）

- **本轮实时会话里就发生了一次"中心重启丢事件 → 边缘离线上报队列 → 72 分钟后补发"**：
  `.142` wscf-api 在 08:43 前后重启，边缘 08:43:11 上报事件 `BOX01-1796690574024-0006` 得到 `Connection refused` → 进离线缓存（日志："事件已进入离线缓存"）→ 09:39/09:54/09:55 多次重试 → **09:55:11 补发成功**。
  对应 `core.transcripts.id=1250`：`ts=08:42:54`、`created_at=09:55:03`，e2e **72.2 min**；10:22 复跑 bench 的 `max=4329612 ms` 就是它。
- **历史脏行**：`id=704–721` 这 18 条的 e2e ≈ **3993–3995 min（≈66.5 h）**，`id=882` 的 e2e 为 29941199 min（明显是异常 ts）——都是历史数据/测试遗留，不是当前链路时延。
- **建议**：`bench_latency.py` 后续加一个"合理上限/补发标记"过滤（例如 e2e>1 h 或 duration=0 的行单列），否则 max 与 P95 会被补发/脏行带偏；临时可用 `--since-min` 限定窗口。**不要删除这些行**（测试数据保留要求），只做统计过滤。

---

## 6. 附：复现命令（只读）

```bash
# 1) 时钟
ssh xb   "date -u; timedatectl; timedatectl timesync-status"
ssh node "date -u; timedatectl; systemctl is-active systemd-timesyncd; journalctl -u systemd-timesyncd -b | tail"
# 2) 两端真实偏差（在 .142 执行；psycopg 读 .156 PG now() 与本地 time.time() 中点法）
cd /home/xb/wscf && .venv/bin/python - <<'PY'
import time,sys; sys.path.insert(0,".")
from app.config import load_config; import psycopg
cfg=load_config("config/config.yaml"); c=psycopg.connect(cfg.db.dsn,autocommit=True)
t0=time.time()*1000; pg=int(c.execute("select (extract(epoch from now())*1000)::bigint").fetchone()[0]); t1=time.time()*1000
print("offset(.142-.156) =", ((t0+t1)/2)-pg, "ms")
PY
# 3) 三段 P50/P95
cd /home/xb/wscf && .venv/bin/python scripts/bench_latency.py --config config/config.yaml --limit 200 --json
# 4) 上行到达节奏（边缘日志；平均 gap / 4 s 即"实时比"）
ssh node "grep -a '连续语音：' /home/wscf/wscf/logs/edge-ingest.log | tail -300 | cut -c1-19"
# 5) 线上断句配置 / 打点开关
ssh node "cat /home/wscf/wscf/edge.yaml; grep -c LATENCY /home/wscf/wscf/logs/edge-ingest.log"
# 6) SSE
curl -s -m 4 -D - -o /dev/null http://127.0.0.1:8502/api/screen/stream   # 200 text/event-stream
curl -s -m 4 -D - -o /dev/null http://192.168.1.142:8080/v1/stream      # 401（需 token）
```

---

## 7. 本次产出与边界

- **新增**：`docs/latency-diagnosis-2026-12-08.md`（本文）。
- **未改**：配置、服务、板子固件、部署脚本、`docs/latency-report.md`（其 2026-12-08 实测段需要按本文结论更新，见待集成项）、任何测试数据。
- **未打印**：任何转写文本/音频内容；文中只出现时间戳、计数、字符数、长度。
