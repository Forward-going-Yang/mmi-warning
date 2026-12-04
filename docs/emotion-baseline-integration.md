# 情绪模块替换：基线偏离接入流水线（2026-12-03）

状态：已上线（2026-12-03 中心机 8501/8502 已验证） | 目标：用「个人基线偏离」替换旧 emotion2vec 情绪判断（旧代码保留但停用）
相关：[emotion-baseline.md](emotion-baseline.md) · [emotion-baseline-pilot.md](emotion-baseline-pilot.md) · [emotion-policy.md](emotion-policy.md)

## 1. 数据流

    浏览器 /live 校准 20s（5×4s）→ portal 保存基线到 data/emotion_baselines/<key>.json
    真实音频 → wscf-api pipeline → 读取基线 → 特征/偏离评分 → 写 transcripts.emotion_label/emotion_score
    → portal-ingest 同步到 PG message.emotion/emotion_score → 8501 后台 / 8502 大屏显示
    （不新增数据库表/列；复用现有 emotion 字段承载「亢奋/低落/正常」+ 偏离分数）

## 2. 基线存储（app/emotion_store.py，已实现）

- 目录：环境变量 WSCF_EMOTION_BASELINE_DIR，默认 data/emotion_baselines/（跨进程同目录）
- key：优先 device.node_id（如 cell-07-bed-01）；没有则用 device_id 或 ip
- 接口：save_baseline / load_baseline / load_record / list_records / delete_baseline
- 文件：{key: 节点, node_id, inmate_id, sample_count, quality, baseline: {feature_stats...}, created_at, updated_at}

## 3. 流水线接入（app/pipeline.py）

- 旧 emotion2vec 不调用（app/adapters/emotion.py 保留，配置开关可回退）；不再使用 grading.assess_emotion。
- pipeline._node_emotion_infer 改为：
  1) node_key = event.node_id（为空则试 event.ip / site ip）
  2) baseline = emotion_store.load_baseline(node_key)；没有则 baseline_assessment={usable:false, reason:"未建立基线"}
  3) 有 audio_path：extract_features(audio_path=...) → score_features(features, baseline) → 组装 baseline_assessment：
     {usable, reason, deviation, direction, label:"亢奋|低落|正常", level, top_features, baseline_quality, baseline_sample_count}
     （方向使用 F0 主导：0.5*f0_median_z + 0.3*f0_iqr_z + 0.2*rms_db_mean_z；阈值 ±1.0）
     且必须「偏离显著」（level=warn/alarm，warn=3.0）才给亢奋/低落标签，否则一律「正常」
  4) state 增加 baseline_assessment；emotion 保持 None
- demo/transcript 落库：db.add_transcript(..., emotion_label=label, emotion_score=deviation)
- 判级必须参与（不能只展示）：
  - baseline 可用（usable 且 level 为 warn/alarm）→ **本次偏离 +2 分并直接产生 L3 线索**（绿色），不再只是辅助证据；
  - 证据 etype=baseline_deviation，proposition 例「声学特征偏离个人正常水平（偏高）」；
  - 与二级关键词共用 300s 弱证据池：同一节点窗口内偏离累计 5 次（2×5=10）或与二级词合计跨 10 分 → **升 L1**；
  - 正常/无偏离不建线索，转写消息 level=NULL（白字）；L1/L2 关键词与硬信号规则保持不变；
  - **平坦方向的大偏离不算异常**（2026-12-03）：L3 与转写情绪标签都要求 level∈warn/alarm **且** |direction|≥1.0，否则按普通消息处理。
  - 传给 LLM 复核的 payload 用 baseline 字段代替旧 emotion 字段
- 保留旧 emotion 代码文件与配置，不删除；可用环境变量 WSCF_EMOTION_MODE=legacy 回退（默认 baseline）。

## 4. /live 后端（app/portal/api/emotion_live.py）

- baseline 完成第 15 段时（2026-12-03 起，原为 5 段），用 emotion_store.save_baseline(node_key, baseline, node_id=node_key, inmate_id=inmate_id) 持久化；返回 saved/key。
- score 支持 node_key：会话基线不存在时从 store 加载（页面刷新/服务重启后仍可继续监测）。
- 新增 GET /api/emotion/live/baselines 列表；DELETE /api/emotion/live/baseline/{key}。
- 保留原内存会话逻辑；阈值与 F0 主导方向不变。

## 5. 前端展示

- 后台 8501：
  - 犯人详情/最近消息里，emotion 字段展示为「偏离：亢奋/低落/正常（分数）」；颜色 亢奋橙红、低落蓝、正常绿；
  - /live 页增加「绑定设备」下拉（node_key 来自 device.node_id 或 ip），校准完成后显示「已保存到设备基线」，监测使用同一 node_key。
- 大屏 8502：消息卡片增加偏离徽标「偏离·亢奋/低落/正常」，犯人卡片可显示最近一次偏离；不显示旧情绪标签。
- 文案统一：仅供参考、需人工复核；不自动报警。

## 6. 接口字段约定

- message.emotion：中文三态（亢奋/低落/正常），旧 emotion2vec 不再写；
- message.emotion_score：偏离分数；
- 缺少基线时 emotion 为空，不显示徽标。
## 7. 上线验证（2026-12-03，中心机）

- 基线：`cell-07-bed-01` 通过 /live 校准 5×4s（quality=ok），文件写入 `data/emotion_baselines/`；
- 注入 high/low 音频 → SQLite transcripts：`亢奋 7.59` / `低落 4.92`；单次偏离 clue 级别 L3，窗口内多次偏离可升 L1（实测「窗口内多次声学偏离，按一级线索留档」）；
- 8501 犯人详情显示「偏离·亢奋 7.9」「偏离·低落 4.9」；8502 大屏消息/犯人卡片显示偏离徽标；旧英文情绪标签不渲染；
- 旧 emotion2vec：模型页标记「已停用」，pipeline 默认不加载模型（`WSCF_EMOTION_MODE=legacy` 可回退）；
- 麦克风：/live 需 127.0.0.1/localhost 或 HTTPS；局域网 HTTP 会提示并可用「上传 WAV 测试」兜底。
