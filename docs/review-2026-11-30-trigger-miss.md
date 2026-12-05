# 不触发 / 不命中 代码审查（2026-11-30）

> 历史存档（2026-12-05 迁移前）；当前拓扑见 [deployment.md](deployment.md) §0。

审查对象：本地 HEAD `d39cda7`；同时用 ssh 连中心 `xb@192.168.1.142`、边缘 `uw@192.168.1.164`、节点 `192.168.1.100` 做了在线取证。
**本次审查本身未修改代码**（审查期间工作区被其他进程连续提交）。审查结论的修复已落地，
见 [ADR-0011](adr/0011-edge-gating-streaming.md) 与 [changelog](changelog.md) 2026-11-30 条目。

---

## 0. 结论（一句话）

**KWS / AED / ASR / 情绪 / 分级引擎本身都是好的**（已用同一批模型在真实语料上复跑验证）；断点在两处，与"不触发、不命中"的现象完全对应：

1. **节点只在本地能量触发后才发 4 秒** —— 目标要求"节点一直采集并转发"，现在是"事件门控"，且触发门限 `max(-40 dBFS, 底噪+10 dB)` 高于现场语音电平，一小时只触发 24 次，上传的还多是被 AGC 放大的底噪 → **不触发**。
2. **中心的演示定级只认"关键词 + 负面情绪"** —— 边缘判出的**声学事件（AED）和硬信号（按键/防拆/危险词）在 demo 模式下被整段丢弃**；而 L2 级 56 个词中心只扫得到 3 个，全靠边缘 KWS 命中才能进分 → **不命中**。

---

## 1. 在线实测证据

### 1.1 节点是活的，但约 2.5 分钟才触发一次

```
$ curl -s http://192.168.1.100/status
{"node_id":"cell-07-bed-01","uptime_s":3601,"wifi":true,"ip":"192.168.1.100",
 "rssi_dbm":-45,"heap_free":244912,"psram_free":6066696,"temp_c":42.4,
 "triggers":24,"uploads":23,"last_http_code":200,"up_dropped":0}
```

3601 s / 24 次 ≈ **150 s 一次**。语音链路正常（RSSI −45、HTTP 200、无丢段），但事件率太低。

### 1.2 边缘收到并上报了，但几乎全是"无命中"

`~/wscf/logs/edge-ingest.log`（节选）：

```
INGEST node=cell-07-bed-01 ip=192.168.1.100 bytes=170873 elapsed_ms=2044 kws=0 aed=0 events=1 reported=1 status=200
INGEST node=cell-07-bed-01 ip=192.168.1.100 bytes=170873 elapsed_ms=2091 kws=0 aed=0 events=1 reported=1 status=200
INGEST node=cell-07-bed-01 ip=127.0.0.1   bytes=151728 elapsed_ms=2053 kws=2 aed=0 events=1 reported=1 status=200
```

170873 B 正好是 4 s/16 kHz/16-bit 单声道 PCM 的 base64（`128000 × 4/3 + JSON`）。`kws=2` 那条是从本机回环发的测试 wav（`有没有人，杀人了`），不是节点。

### 1.3 引擎没问题：同一批模型在 16k 真实语料上命中正确

在边缘盒上用**生产配置**（`edge.yaml`）实跑 `edge.kws` / `edge.aed`，先把 `demo-inputs/audio/录音` 用 ffmpeg 转成 16 kHz 单声道：

| 素材 | KWS | AED |
|---|---|---|
| 有没有人，杀人了 | 有没有人@1760、杀人了@2760 | — |
| 有人吗，出事了 | 有人吗@560、出事了@1460 | — |
| 有人吗，厕所没纸了 | 有人吗@1160 | — |
| 你别过来，别过来 | 你别过来@1460、别过来@2160 | — |
| 真没意思，活着太累了 | 活着太累@2460 | — |
| 玻璃.wav | — | glass_break 0.82 |
| 碎裂.wav | — | glass_break 0.49 |
| 金属碰撞.wav | — | metal_scrape 0.69 |

**KWS 248 条关键词 token 全部通过 tokens.txt 校验**（0 条非法），`@` 分隔格式与模型自带 `keywords.txt` 一致。结论：**模型、词表、阈值、流式用法都不是"不命中"的原因**。

### 1.4 真正不命中的是节点上传的那几段音频

把中心 `data/clips` 里节点最新 4 段原始音频拿下来，直接喂生产 KWS（并做放宽实验）：

| 片段 | 时长 | RMS | KWS 默认(1.0/0.25) | 放宽(score 5.0 / thr 0.05 / 增益 8×) | 中心 ASR 转写 |
|---|---|---|---|---|---|
| 000039 | 4.00 s | −27.4 dB | 0 | 0（只有噪声假命中"我不行了"） | `课上课上课课。` |
| 000119 | 4.00 s | −24.0 dB | 0 | 0 | `。` |
| 234844 | 4.00 s | −30.7 dB | 0 | 0 | `他不鸟我，我活不下去。`（幻觉） |
| 234605（对照：本机发的测试） | 3.55 s | −19.0 dB | 有没有人、杀人了 | 同左 | `我靠，有没有人啊，杀人了。` |

逐帧分析：000039 过零率 0.55（宽带噪声）；000119 峰值 0.0 dB（削顶）；234844 前 1.4 s 只有 −45…−50 dBFS，1.4 s 后一个瞬态。**这些片段里没有可识别的人声** —— 节点录到并上传的是底噪/瞬态，不是说话。

### 1.5 中心：事件真的进来了，但只会产出"噪声 L3"

`data/wscf.db`：

```
transcripts 1007: text='。'                     emotion=disgusted 0.926
transcripts 1006: text='课上课上课课。'          emotion=neutral   0.990
transcripts 1005: text='我要是他妈的操傻逼。'    emotion=happy     0.988
clues C-002183: L3 demo_score=2 demo_emo=2（"。"+disgusted）
```

`transcripts` 表 2 小时 1013 条，但 23:45 把边缘切成 `audio.source: none` 后事件率从 **≈660 条/小时 → 约 14 条/7 分钟**（文件回放的假音频停了）。L3 线索全是"噪声 + emotion2vec 高置信负性标签"。

---

## 2. 根因清单

### A. 节点固件：不触发（阻断）

| # | 位置 | 事实 |
|---|---|---|
| A1 | `firmware/.../xiao_esp32s3_sense.ino:461-480` | 未触发分支只写环形缓冲就 `return`，**一个字节都不发**；无 VAD、无心跳、无"未触发也上报"。这与目标"节点一直采集并转发"直接冲突。`/status` 的 24 次/小时就是它的量化。 |
| A2 | `ino:30-33, 449-456` | `TRIGGER_DBFS -40` 与 `底噪+10 dB` 取大 → 实际门限恒 ≥ −40 dBFS；现场上传音频原始 RMS 约 −45 dBFS，只有瞬态（关门/碰桌）能过。这也解释了为什么上传片段 RMS 在 −24…−30（AGC 把底噪放大 8× 拉到 −27）。 |
| A3 | `ino:146-162, 314` | AGC 只作用于首传 4 s，且上限 8×：底噪被放大 18 dB 后当成"音频"发出去 → 中心 ASR 只能幻觉、KWS 必然 0 命中。`energy_db` 也在 AGC 之后算，恒 ≈ −20 dBFS，掩盖真实电平。 |
| A4 | `ino:461-462` vs `483-486` | 录制期间环形缓冲**不更新**：第 2 段开始的"2 秒预录"取到的是上一段触发前的旧音频，首传前半段张冠李戴。 |
| A5 | `ino:101-105, 83` | `if (!g_wifi_ok) 直接丢弃本段`，无离线队列；续传 `extended` 只发一次不重试。 |

> 协议层**没有问题**：`node_id / ts(缺省) / sample_rate=16000 / channels=1 / audio_b64 / audio_format=pcm_s16le / energy_db / meta / phase / request_id / supports_continuation` 与 `edge/ingest_server.py` 逐字段对齐，base64 标准填充、不支持 chunked 也无影响，最大请求 2.56 MB < 4 MiB 上限。

### B. 边缘：命中/未命中的上报被吞（阻断）

| # | 位置 | 事实 |
|---|---|---|
| B1 | `edge/ingest_server.py:559, 568, 582` | `defer = continuation_enabled and supports_continuation` → 首传一律 `report=False`；**只有 `kws or aed` 命中才登记 pending**。于是"未命中"既不上报、也不进 sweep 补报，`report_all: true` 完全救不回来（`edge/main.py:468` 的 report_all 分支被 `report=False` 在 523-528 行提前 return 掉）。固件恒发 `supports_continuation: true`，所以只要 `continuation_enabled: true` 就会踩。 |
| B2 | `edge.yaml.example:124-141` 与 `:162-166` | 两个顶层 `ingest:` 键。PyYAML 实测：`{'continuation_enabled': True, 'continuation_max_s': 60.0, 'continuation_ttl_s': 65.0, 'continuation_max_pending': 32}` —— 第一段的 `report_all/enabled/host/port/max_bytes/allow_cidrs/serialize` **全部静默丢弃**。按文档把 `report_all: true` 写进第一段 = 不生效。 |
| B3 | `edge/config.py:71` vs `app/pipeline.py:603, 615, 1031` | AED 边缘 0.35 就进 `aed[]`，中心 `>=0.5` 才算 `acoustic_hit`/`aed_strong`/证据项。0.35–0.49 是一整段死区（`docs/aed-evaluation.md` 记录的叮当 0.316 就在里面）。 |
| B4 | `edge/config.py:131` | `report_all` 默认 `False`：`edge/main.py:468-477` 无命中直接 `skipped_no_evidence` 丢弃。 |

### C. 中心：进了中心也不出线索（阻断/高）

| # | 位置 | 事实 |
|---|---|---|
| C1 | `app/pipeline.py:693-703`（demo 块）+ `grading.py:701, 725` | demo 分支**完全没看 `hard_signal` 与 `aed_strong`**，直接 `result.level = demo_level`；`demo_level is None` → `demo_no_clue=True` → `clue=None` 不落库。实测：`打人了/出人命/自残/撞墙/救护车`（硬信号）**0 分丢线索**；`打死你/弄死你/拿刀` 只到 **L2 留档不推送**。`DANGER_PATTERNS` 77 条里 **44 条不在等级表**（自伤类 9 条全部不在）。已用当前 `grading.py` 实测复现该表。这与 `docs/scoring.md`、changelog 里"L1=关键词一级/硬信号"矛盾，也和目标里"盒子判断有没有声学事件"矛盾。 |
| C2 | `app/pipeline.py:335` | `keyword_hits = grading.scan_danger_words(text)` 只扫 77 条硬信号词 + 弱意图；**233 条两级词表没有参与转写扫描**。实测中心文本扫描可达率：**L1 55/177、L2 3/56**。二级词（别推我/我受不了了/放过我…）只能靠边缘 KWS 命中经 `edge_keyword_hits` 进来 → 边缘不命中，链路就断。 |
| C2b | `config/keywords.zh.txt` 末 15 条 + `grading.py:701` | 15 条黑话探针（开饭/老地方/上路/见阎王…）没有等级行，demo 记分恒 0 → 在本段无关键词/情绪时直接 `demo_no_clue`，只能靠"2 票语义兜底 L2"；`demo_use_llm: false`（模板默认）时黑话完全不产生结果。而"黑话"正是目标里要求中心判断的一路。 |
| C3 | `app/pipeline.py:670, 678`（只在 `if demo_cfg:` 内赋值）→ `901-902`（无条件使用） | `demo_mode=false` 时 `_persist(...)` 抛 `NameError: current_score`。`config.yaml.example` 模板默认就是 `demo_mode: false`；API 先 `insert_event` 再跑 pipeline，异常后 events 有行、clues 无行，边缘同 `event_id` 重试又走幂等分支返回 `clue_id=null` → **该条音频永久丢失**。 |
| C4 | `app/config.py:182` + `:362`（展开清单无此项）+ `grading.py:563`（`except OSError: table = {}`） | `keyword_levels_path` 是相对路径且不按 `WSCF_BASE_DIR` 解析；读失败静默空表 → 所有词 `level=None` → 演示记分恒 0。线上中心 `WorkingDirectory=/home/xb/wscf` 恰好对了，属"换个启动目录就全哑"的定时炸弹；单测用绝对路径所以永远发现不了。 |
| C5 | `app/pipeline.py:901-902` + `db.sum_demo_points` | 关键词线索也会写入 `demo_emo=2` → 污染情绪窗口；一条"二级词+愤怒"的 L2 线索会替情绪窗口加分，可能凑出假 L1。 |
| C6 | `grading.py:692` + 实测 | `DEMO_EMO_MIN_SCORE=0.85` + 白名单。emotion2vec 对**纯噪声**会给 `disgusted 0.926`（transcripts 1007），于是噪声片段稳定 +2 分；按 2 分×5=10 的规则，**噪声 5 段就能凑出一次假 L1 推送**。这是"该命中不命中、不该命中乱命中"的同一处根因。 |
| C7 | `grading.py:739-746` + `push.py` | "跨阈值只推一次"没有持久状态：跨过 10 分那一次若 `push.enabled=false`、或 `list_staff(on_duty=True)` 为空返回 `[]`（不落 pushes 行），后续同源证据只会是 L2/L3，**永不补推**。 |
| C8 | `app/pipeline.py:914` | `errors` 只在成功分支返回；ASR/情绪/黑话降级、三员全弃权都只写进 state 后丢弃 → 现场"看起来正常就是不出线索"，无任何日志线索。 |

---

## 3. 与目标的差距

| 目标 | 现状 | 差什么 |
|---|---|---|
| 节点一直采集并转发音频 | 能量触发才发 4 s，约 150 s 一次；无心跳/无未触发上报 | `ino:461` 加"未触发也每 N 秒发 1 段"或 `CONTINUOUS_UPLOAD` 宏；门限 `-40 → -55`、`floor+10 → floor+6`；ring 改为无条件写入 |
| 边缘盒子判断关键词 + 声学事件 | KWS/AED 正常，但 `report_all` 被 defer 架空、示例配置重复键、AED 0.35/0.5 断层 | B1/B2/B3 |
| 中心做语义/情绪/黑话/转写 | 转写与情绪在跑，但只对"送到中心的片段"；关键词只看 77 词硬信号 | C2（扫两级词表）、C3（非 demo 必崩） |
| L3 = 仅负面情绪留档 | 是，但噪声也被判成负性 → 假 L3 | C6（加语音有效性/转写非空门槛） |
| 满 5 次升级 L1 推送狱警 | 等价实现为 2 分×5=10 分（`docs/scoring.md`），但：`emotion_burst_count` 已被删（5 不可配）；跨阈值只推一次且失败不补推；情绪分被关键词线索污染 | C5/C7 + 把"5 次"显式化（`prior_emo < 10 <= prior_emo+cur_emo` 保留即可，但要加"推送失败重试"与"计数只算纯情绪 L3"） |
| L2 = 关键词二级/威胁留档 | 是，但 56 个二级词中心只扫得到 3 个 | C2 |

---

## 4. 建议修复顺序（含补丁）

### P0（让演示/现场立刻"能触发、能命中"）

1. **节点门限 + 持续上报**（`ino:30-33, 449-456, 461`）
   ```cpp
   #define TRIGGER_DBFS   -55.0f   // 先保证录到；误报靠 /status 的 triggers 回调
   ...
   float trig_db = (g_floor_db + 6.0f) > TRIGGER_DBFS ? (g_floor_db + 6.0f) : TRIGGER_DBFS;
   ```
   另加"未触发兜底"：每 60 s 若一次都没发过，就把最近 4 s（含底噪）按 `primary` 发一次（或加 `#define CONTINUOUS_UPLOAD 1` 做 4 s 连续上传）。ring 改为读帧后无条件 `ring_push`。
2. **ingest 的 report_all 不再被 defer 架空**（`edge/ingest_server.py:559`）
   ```python
   report_all = bool(getattr(self.ingest, "report_all", False))
   defer = self._continuation_enabled() and bool(request.supports_continuation) and not report_all
   ```
3. **演示模式必须认硬信号与声学事件**（`app/pipeline.py:683-691`）
   ```python
   rule_level = grading.LEVEL_L1 if hard_signal is not None else (
       grading.LEVEL_L2 if aed_strong else None)
   candidates = [lv for lv in (rule_level, score_level, semantic_level) if lv is not None]
   demo_level = min(candidates) if candidates else None
   ```
4. **修 `demo_mode=false` 的 NameError**（`app/pipeline.py` 在 `if demo_cfg:` 之前初始化）
   ```python
   current_score = 0
   cur_points = {"kw1": 0, "kw2": 0, "emo": 0}
   ```
5. **`edge.yaml.example` 合并两个 `ingest:` 块**（保留 4 个 continuation 键），并在 `edge/config.py:_read_yaml` 用自定义 SafeLoader 对重复键报错。

### P1（让中心真正"接到语义"）

6. **中心扫两级词表**（新增 `grading.scan_level_words(text)`，在 `pipeline.py:335` 之后并入 `keyword_hits`），这样 L2 词不再只依赖边缘 KWS。
7. **AED 阈值统一**：`edge.yaml` 的 `aed.min_conf` 改 0.5（或把中心阈值做成配置并与边缘联动校验），改一处不够，`pipeline.py:603/615/1031` 三处要一起。
8. **情绪计分加"语音有效性"门槛**：`transcript` 非空且长度 ≥2 字、或片段能量/时长达标，才允许 +2；否则噪声会凑出假 L1。
9. **`keyword_levels_path` 按 base_dir 解析** + `load_keyword_levels` 失败 `logger.error`，别静默空表。
10. **情绪分只记在纯情绪 L3 上**（`demo_emo` 仅在 `kw1==kw2==0` 时写），避免污染窗口。
11. **推送补推**：跨阈值那次推送失败（无人在岗/未启用）也要落 `pushes` 行，重连后补发；`pushes(clue_id,target)` 加唯一索引。

### P2（稳态）

12. 节点离线队列 + 续传分片（≤8 s/片）+ SNTP 时间；`reporter` 发送移出推理锁（现在中心不可达时每片段阻塞 1+2 s，会触发 `drop_policy` 丢片段）；`errors` 输出到 API 返回与日志。

---

## 5. 现场 5 分钟复核命令

```bash
# 节点：triggers 是否随说话增长、ip 是否在 192.168.1.0/24
curl -s http://192.168.1.100/status
# 边缘：看 kws/aed 计数与 report_all/continuation 实际生效值
tail -f ~/wscf/logs/edge-ingest.log | grep -E 'INGEST|KWS 命中'
python3 -c "import yaml;print(yaml.safe_load(open('$HOME/wscf/edge.yaml'))['ingest'])"
# 中心：最近线索与转写
sqlite3 ~/wscf/data/wscf.db "select clue_id,level,demo_kw1,demo_kw2,demo_emo,chair_summary from clues order by rowid desc limit 5"
```

---

## 6. 取证说明

- 本报告中"引擎复跑"是在边缘盒上用生产 `edge.yaml` 直接调用 `edge.kws.KeywordSpotterEngine` / `edge.aed.AudioTaggingEngine`，未改任何文件。
- `docs/scoring.md`（其他进程 00:07 新增）把"2 分×5=10"固化为权威口径；本审查按其口径核对代码，未发现新的计分口径冲突，但 `emotion_burst_count` 被删除后，"5 次"变成隐式常量，无法现场标定。
