# 个人语音基线偏离（emotion baseline，M1 离线验证）

状态：已接入主链路（2026-12-03，见 emotion-baseline-integration.md）；M1 离线模块仍在，用于标定与 eval | 版本：1.0 | 日期：2026-12-02 | 责任人：研发组

## 1. 背景与定位

现网 emotion2vec+ 在本场景没有判别力（TTS 高危/正常分布一样、倒放仍判 happy、生产库 24 条
情绪证据中负性为 0），详见 [emotion-policy.md](emotion-policy.md)。已决定：

- **主路线**：个人基线偏离（纯 DSP + 统计，CPU 可跑）+ 文本语境复核（现有 Qwen）；
- **categorical 情绪**（emotion2vec）只做弱辅助，不再单独决定级别。

设备与犯人已 1:1 绑定，同一设备长期采集同一人的声音，因此可以按节点（设备）建立“个人常态”
基线，用新片段相对自身常态的偏离程度作为声学线索，而不是把声音映射成“开心/愤怒”标签。

M1 只交付离线模块、自测/评测脚本和本设计说明，**不修改 pipeline**；等拿到现场标注样本后，
在 M2 做阈值标定与灰度接入。

## 2. 处理流程

```
WAV --(16bit PCM, 单/立体声, 任意采样率)--> 16kHz 单声道
  --> 25ms 帧 / 10ms 帧移 --> 帧能量 dB
  --> 噪声底 = 帧能量 10 分位（下限 -70dB）
  --> 语音门限 = 噪声底 + 10dB --> VAD（voiced 帧）
  --> 12 项声学/韵律特征 (+ 可选 char_rate)
  --> 质量门控：时长/有声比/削波/SNR
  --> 与个人基线逐特征稳健 z --> deviation / direction / level
```

实现：`app/emotion_baseline.py`，仅依赖 **numpy + 标准库**（wave/sqlite3/json/...），
不引入 librosa/scipy；中心 venv 已具备 numpy。

## 3. 特征

| 特征 | 说明 |
|---|---|
| `duration_s` | 片段时长（只作门控/元数据，**不参与评分**，见 §6） |
| `voiced_ratio` | voiced 帧数 / 总帧数 |
| `pause_ratio` | 首末语音帧之间 >200ms 停顿总时长 / 有声总时长（不计采集首尾补零） |
| `rms_db_mean` / `rms_db_std` | **语音帧**（voiced）能量均值/标准差；全静音时退化为全帧统计 |
| `peak_db` | 全片段样本峰值 dBFS |
| `clipping_ratio` | 绝对幅值 >= 0.99 的样本占比 |
| `f0_median` / `f0_iqr` / `f0_std` | 自相关 F0（50~500Hz，50ms 分析窗，归一化峰值强度 >= 0.3，仅 voiced 帧；取第一个足够强的局部极大抑制 2T/3T 倍频） |
| `syllable_rate` | 能量包络峰个数 / 有声秒数；峰间最小 120ms（贪心去重） |
| `spectral_centroid_mean` | voiced 帧谱质心均值（Hz） |
| `char_rate`（可选） | 有 `text` 时：非空白字符数 / 有声秒数 |

另有诊断字段（不参与统计/评分）：`snr_proxy_db`、`noise_floor_db`（含 -70dB 下限）、
`noise_floor_raw_db`、`speech_level_db`、`n_frames`、`n_voiced_frames`、`voiced_s`、
`syllable_peaks`、`input_duration_ms`。

**噪声底下限 -70dB 的原因**：纯数字静音（TTS/合成音）的 10 分位是 -120dB，若直接用
“噪声底 + 10dB”作门限会得到 -110dB，衰减尾巴也会被当成语音，导致 `rms_db_std`、
`rms_db_mean` 失真。加 -70dB 下限后，真实监室录音（实测噪声底 -54dB 左右）不受影响。

## 4. 质量门控

| 项 | 阈值 |
|---|---|
| 时长 | `duration_s >= 0.8` |
| 有声比 | `voiced_ratio >= 0.25` |
| 削波 | `clipping_ratio < 0.01` |
| 信噪比 | `snr_proxy_db = speech_level_db - noise_floor_db >= 8` |

不通过时 `usable=False` 且 `reason` 给出逐项原因，**特征照常返回**；不可用样本不参与基线构建。
现场 64 段真实片段实测：正常片段通过率 54/60（声学特征层面），主要被剔除原因是
`voiced_ratio < 0.25`（片段内长时间无人说话）。

## 5. 个人基线

- 只用 `usable=True` 的样本（缺少 `usable` 字段的历史特征视为可用）；
- 每特征：`median` + `mad = 1.4826 * MAD`；MAD=0 时回退标准差，再兜底 `1e-3`；
- 样本数 >= 5 → `quality=ok`，否则 `insufficient`（仍可落库，仅用于调试）；
- 输出：`{version: 1, sample_count, quality, feature_stats: {name: {median, mad}}, created_at}`。

**评分时 scale 还有逐特征最小分辨率先验**（`FEATURE_SCALE_FLOORS`，如 `rms_db_mean` 0.5dB、
`peak_db` 0.5dB、`f0_median` 5Hz、`syllable_rate` 0.25/s、`voiced_ratio` 0.02）。原因：
基线在理想条件下（固定切片、同一设备、合成音）逐特征 MAD 可能接近 0，此时 0.1dB 抖动会被
放大成 10 sigma，造成假报警；下限相当于“该特征多少差异才算测得出”。

## 6. 评分

- 逐特征 robust z：`z = (x - median) / max(mad, FEATURE_SCALE_FLOORS[name])`；
- `deviation` = 绝对 z 最大的 3 项均值（多特征联合偏离，抑制单特征偶发噪声）；
- `direction = 0.40*z(rms_db_mean) + 0.35*z(f0_median) + 0.25*z(syllable_rate)`（可用项归一化）：
  **正 = 激活偏高**（更响/更高/更快），**负 = 抑制/低沉**；`|direction| < 0.5` 记 flat；
- `level`：`deviation >= alarm(7.0)` → alarm，`>= warn(5.0)` → warn，否则 normal；
  （2026-12-03 由 2.5/3.5 收紧为 warn=5.0/alarm=7.0：15 句校准留出正常话 deviation 上限 4.30，5.0 才 0 误报；依据 app/emotion_baseline.py:133-134）
  质量门控不过或基线 `sample_count < 5` → `invalid`；
- 输出字段：`usable`、`reason`、`deviation`、`direction`、`direction_label`、`level`、
  `top_features`（前三 `name/z/direction`）、`feature_z`、`baseline_quality`、
  `baseline_sample_count`、`thresholds`。

**为什么 duration_s 不参与评分**：片段长度由采集/切片参数决定，不是说话人状态；真实数据里
同一节点切片长度固定（实测 60 段均为 4.00s），基线 MAD=0，一旦评分片段是 6.4s（如 demo 的
异常音频）就会仅因长度差异产生巨大 deviation。M2 若切片长度稳定，该特征在基线中也退化为
零方差，因此显式排除（仍保留在特征与基线统计里，便于排查）。

**阈值选择理由**：稳健 z 近似以 σ 为单位，单特征 `|z| >= 2.5` 已属少见；取 top3 均值要求
“多个特征同时偏离”才升 warn，降低单一特征抖动误报。5.0/7.0 是工程初值，**尚未用现场标注数据标定**：
M2 建议用现场正常样本 deviation 的 95/99 分位确定 warn/alarm，再用人工标注异常片段校准召回。

## 7. M1 离线工具的 SQLite 存储（生产基线走 JSON）

> 本节只描述 M1 离线标定模块 `app/emotion_baseline.py` 的自带 SQLite 存储；生产链路的个人基线由 `app/emotion_store.py` 存为 `sy_data/emotion_baselines/<key>.json`，不写 SQLite。

```sql
CREATE TABLE IF NOT EXISTS emotion_baseline (
  node_id      TEXT PRIMARY KEY,
  inmate_id    TEXT,
  version      INTEGER,
  sample_count INTEGER,
  features     TEXT,      -- feature_stats 的 JSON
  quality      TEXT,      -- ok | insufficient
  created_at   INTEGER,
  updated_at   INTEGER
);
```

接口：`save_baseline(db_path, node_id, inmate_id, baseline)`（node_id 主键，重复 enroll 覆盖，
保留首次 created_at）、`load_baseline(db_path, node_id)`（不存在返回 None，不创建文件）、
`list_baselines(db_path)`。只持久化特征统计，不存原始音频。

## 8. CLI

```bash
# 建基线（目录内所有匹配的 WAV；默认数据库 ~/wscf/data/wscf.db，本地不存在请显式 --db）
python -m app.emotion_baseline enroll --node N001 --inmate P001 --dir /data/clips/n001 --db ./wscf.db

# 单文件打分
python -m app.emotion_baseline score --node N001 --wav clip.wav --db ./wscf.db

# 离线评测：manifest 每行“文件路径<TAB>标签”，路径相对 manifest 所在目录
python -m app.emotion_baseline eval --db ./wscf.db --node N001 --manifest manifest.tsv

# 列出全部节点基线
python -m app.emotion_baseline list --db ./wscf.db
```

`score` 阈值可用 `--warn/--alarm` 覆盖。`eval` 按标签输出 `n / usable / deviation 均值、
最大 / warn 比例 / level 分布`。默认数据库不存在时命令返回 2 并提示显式 `--db`，不会误建目录。

## 9. 自测与冒烟（2026-12-02 快照）

```bash
cd /home/Nain_an/Games/WSCF
.venv-portal/bin/python scripts/test_emotion_baseline.py   # 退出码 0/1
```

结果：**PASS=110，FAIL=0，SKIP=0，REPORT=2**（约 3.5s）。覆盖：WAV 读取/8k 立体声重采样/
损坏与 8bit/空文件、质量门控、特征语义、基线统计、评分（正常 vs 更响 +10dB / 基频 +40Hz /
音节率更快 / 更轻、方向、阈值、门控、重复一致性）、SQLite 存取与覆盖、CLI 四子命令端到端。

**demo 冒烟**（`demo-inputs/audio`，normal 按 VAD 切 9 个 1.2s 重叠窗建基线，anomaly 整段打分）：
`deviation=3.968`、`direction=+1.745 (high)`、`level=alarm`，top_features：
`f0_median z=+6.19`、`f0_iqr z=+4.49`、`f0_std z=+1.23`。

**真实音频冒烟**（`.dev-data/emotion-sample`，未人工标注，只作分布观察，**不作验收结论**）：
前 40 段 normal 建基线（可用 36/40，quality=ok），剩余 20 段 normal + 4 段 anomaly：

| 组 | n | 可用 | deviation mean/median/max | warn+alarm | invalid |
|---|---|---|---|---|---|
| 留存 normal | 20 | 18 | 1.677 / 1.584 / 2.435 | 0（0.0%） | 2（门控未过） |
| anomaly | 4 | 4 | 6.589 / 6.589 / 6.589 | 4（alarm） | 0 |

anomaly `direction=+2.114 (high)`，top_features：`rms_db_std z=+7.32`、`peak_db z=+6.69`、
`rms_db_mean z=+5.75`；anomaly deviation 均值约为留存 normal 的 3.9 倍。

**必须说明的数据问题**：这 4 个 anomaly 文件内容完全相同，且与
`demo-inputs/audio/demo-anomaly.wav` 的 md5 一致——是**干净 TTS**（噪声底 -120dB），
而 normal 是真实监室片段（噪声底中位 -54dB）。两者声学域不同，deviation 偏高里包含域差异
成分，不能当作情绪判别准确率；只验证了“真实音频可提取特征、可建基线、可打分”的链路。

## 10. 已知局限

1. **伪装平静/抑制**：基线偏离只说明“和本人常态不一样”，不说明情绪极性或风险。有人被威胁时
   会压低声音、收敛情绪，deviation 可能很低；**不能因为“未偏离”就排除风险**。本模块只能作为
   辅助线索，必须和文本、行为、场景证据共同判级。
2. **F0 噪声**：真实监室常有多人交谈/电视/混响，自相关 F0 会出现倍频错误和清音误判。实测
   基线 `f0_median` 的 MAD 达 60Hz，灵敏度不高；需要更好的 VAD/降噪或说话人分离才能提升。
3. **单段基线**：enroll 片段与待打分片段的长度、内容分布可能不同；虽然 duration_s 已排除，
   但 `voiced_ratio/pause_ratio/rms_db_std` 仍受片段内容影响。建议每节点用 20~40 段、
   覆盖不同时段与说话内容的样本建基线，不要只用一条 clip。
4. **阈值未标定**：5.0/7.0 是初值；真实正常样本 deviation 上限已到 2.4（n=18），需要更多样本
   估计分位数。M2 必须用现场数据重新标定，并按节点/在押人员分层检查误报。
5. **漂移**：同一人长期声音会变（感冒、疲劳、持续低落），房间/麦克风也会变；建议基线按周期
   （如 30 天或每 N 条新样本）滚动更新，并在换设备/换监室时重建。
6. **域差异与数据饥渴**：当前只有真实 normal 片段，anomaly 是 TTS；真正标定需要现场负性情绪
   片段（本次未下载中心 `~/wscf/data/clips`）。在有标注数据前，本模块只宣称为“离线 M1”。

## 11. M2 接入 pipeline 的建议接口

原则：**只增不改**、失败不阻塞主流程、默认关闭灰度开启。

1. **配置**（config.yaml `grading` 或新 `emotion_baseline` 段）：
   `enabled`（默认 false）、`db_path`（默认 `~/wscf/data/wscf.db`）、
   `warn_threshold`（5.0）、`alarm_threshold`（7.0）、`min_baseline_samples`（5）、
   `baseline_cache_ttl_s`、`max_abs_reliability`（如 0.6，沿用情绪证据上限）。
2. **计算位置**：在现有 `pipeline._node_emotion_infer` 并行节点内追加（与 categorical 情绪同一
   节点、互不阻塞）：`base = load_baseline(db, node_id)`（进程内按 node 缓存）→
   `features = extract_features(audio_path=..., text=transcript, duration_ms=event.duration_ms)` →
   `score = score_features(features, base)`；任何异常只写 `state["errors"]`，不改变判级。
3. **新增 state 字段** `emotion_baseline: Optional[dict]`（不要复用 `emotion` 字段，避免和
   emotion2vec 混淆），建议结构：

   ```json
   {
     "usable": true, "reason": null, "level": "warn",
     "deviation": 5.73, "direction": 2.42, "direction_label": "high",
     "top_features": [{"name": "rms_db_mean", "z": 3.21, "direction": "up"}],
     "feature_z": {"rms_db_mean": 3.21, "f0_median": 2.1},
     "baseline_quality": "ok", "baseline_sample_count": 36,
     "thresholds": {"warn": 5.0, "alarm": 7.0},
     "snr_proxy_db": 16.3, "voiced_ratio": 0.52, "duration_s": 4.0
   }
   ```
4. **证据映射**：`usable && level != normal` 时写一条 acoustic 证据（etype 如
   `voice_baseline_deviation`，proposition 用 `top_features` 生成中文描述，如“响度/动态较个人
   基线偏高（warn）”），reliability 建议 `warn=0.4 / alarm=0.6`，且**不得单独作为 L1 依据**；
   在主席说明与 `emotion_assessment` 附近记录“个人基线偏离”，由现有文本/规则证据主导判级。
5. **与文本的矛盾处理**：沿用 [emotion-policy.md](emotion-policy.md) 的“矛盾抑制”原则——文本
   已命中高危而声学基线未偏离（伪装平静）时，不展示“情绪正常”，只记留档并提示人工复核；
   反过来基线与高危文本一致时也只作为辅助证据。
6. **enroll 运维**：节点部署/换人时由运维脚本或 portal 后台创建基线（可复用本模块 CLI 或
   直接 import `build_baseline + save_baseline`），期间避免高危时段；只落特征统计，不传原始音频。
7. **评测**：M2 用人工标注的现场片段做 manifest（正常/负性/高危），复用 `eval` 子命令输出
   deviation 分布与误报率，再确定阈值；M1 的 110 项自测可保留为回归测试。

## 12. 变更记录

| 日期 | 版本 | 说明 |
|---|---|---|
| 2026-12-02 | 1.0 | M1：离线模块 + 自测/评测 + demo/真实音频冒烟；未接入 pipeline |
