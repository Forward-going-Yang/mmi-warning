# 情绪模块替换：基线偏离接入流水线（2026-12-03）

状态：已上线（2026-12-03 验证）| 2026-12-05 起基线偏离计算在 **.156 边缘**执行，事件带 `emotion`；判断机 .142 优先使用、缺失时本地兜底 | 目标：用「个人基线偏离」替换旧 emotion2vec（旧代码保留但停用）
相关：[emotion-baseline.md](emotion-baseline.md) · [emotion-baseline-pilot.md](emotion-baseline-pilot.md) · [emotion-policy.md](emotion-policy.md)

## 1. 数据流

    浏览器 /live 校准 20s（5×4s）→ portal(.156) 保存基线到 sy_data/emotion_baselines/<key>.json
    真实音频 → 边缘(.156) 读取基线 → 特征/偏离评分 → 事件带 emotion → wscf-api(.142) 优先使用
    （事件无 emotion 时 .142 本地基线兜底）→ 写 transcripts.emotion_label/emotion_score
    → portal-ingest 同步到 PG message.emotion/emotion_score → 8501 后台 / 8502 大屏显示
    （不新增数据库表/列；复用现有 emotion 字段承载「亢奋/低落/正常」+ 偏离分数）

## 2. 基线存储（app/emotion_store.py，已实现）

- 目录：环境变量 WSCF_EMOTION_BASELINE_DIR，默认 **sy_data/emotion_baselines/**（跨进程同目录；旧 data/emotion_baselines 首次访问自动迁移）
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
     （方向使用 F0 主导：0.5*f0_median_z + 0.3*f0_iqr_z + 0.2*rms_db_mean_z；阈值 ±2.0（2026-12-04 复核代码：app/pipeline.py:39））
     且必须「偏离显著」（level=warn/alarm，warn=5.0）才给亢奋/低落标签，否则一律「正常」
  4) state 增加 baseline_assessment；emotion 保持 None
- demo/transcript 落库：db.add_transcript(..., emotion_label=label, emotion_score=deviation)
- 判级必须参与（不能只展示）：
  - baseline 可用（usable 且 level 为 warn/alarm）→ **本次偏离 +2 分并直接产生 L3 线索**（绿色），不再只是辅助证据；
  - 证据 etype=baseline_deviation，proposition 例「声学特征偏离个人正常水平（偏高）」；
  - 与二级关键词共用 300s 弱证据池：同一节点窗口内偏离累计 5 次（2×5=10）或与二级词合计跨 10 分 → **升 L1**；
  - 正常/无偏离不建线索，转写消息 level=NULL（白字）；L1/L2 关键词与硬信号规则保持不变；
  - **平坦方向的大偏离不算异常**（2026-12-03）：L3 与转写情绪标签都要求 level∈warn/alarm **且** |direction|≥2.0（2026-12-04 复核代码：app/pipeline.py:39），否则按普通消息处理。
  - 传给 LLM 复核的 payload 用 baseline 字段代替旧 emotion 字段
- 保留旧 emotion 代码文件与配置，不删除；可用环境变量 WSCF_EMOTION_MODE=legacy 回退（默认 baseline）。

## 4. /live 后端（app/portal/api/emotion_live.py）

- baseline 完成第 15 段时（2026-12-03 起，原为 5 段），用 emotion_store.save_baseline(node_key, baseline, node_id=node_key, inmate_id=inmate_id) 持久化；返回 saved/key。
- score 支持 node_key：会话基线不存在时从 store 加载（页面刷新/服务重启后仍可继续监测）。
- 新增 GET /api/emotion/live/baselines 列表；DELETE /api/emotion/live/baseline/{key}。
- 保留原内存会话逻辑；阈值与 F0 主导方向不变。

## 4.1 设备管理页（8501）与数据根（2026-12-04）

- **数据根统一到 sy_data/**：基线文件在 `sy_data/emotion_baselines/<sha1(key)[:20]>.json`，
  旧 `data/emotion_baselines/` 首次访问自动迁移；Demo 档案在 `sy_data/emotion_demo/profiles/`。
- **设备 ↔ 基线 1:1**：key = `device.node_id`（缺省回退 IP / device_id），与流水线同口径，
  所以一台设备只能有一份基线；重复校准是覆盖。
- 设备管理页「基准线」列：未建立 / 已建立（N 段 · quality · 时间）+ 查看 / 校准 / 删除。
- 校准两种来源：
  - **从 Demo 档案导入**（`sy_data/emotion_demo/profiles/<名字>`，适合先用 Demo 采好再绑设备）；
  - **上传 1~10 段 WAV**（现场校准，走同一套 `extract_features / build_baseline`）。
- 接口：`GET/PUT/DELETE /api/devices/{id}/baseline`、`GET /api/devices/baseline-profiles`；
  `GET /api/devices` 每行内联 `baseline` 摘要。
- 删除基线后，该设备在流水线里等同「未建立基线」：不出偏离证据、不写情绪标签，不会报错。

## 4.2 大屏展示（8502，2026-12-04）

- 每条转写的 `message.emotion_detail` 由流水线 `app.emotion_profile.build_detail()` 生成，
  经 SQLite `transcripts.emotion_detail` → ingest → PG `message.emotion_detail` 同步。
- 大屏消息卡只显示**一行**徽标「悲伤 99%」（愤怒橙红 / 喜悦金黄 / 悲伤蓝 / 焦虑紫）。
  展示门槛（2026-12-04 用户口径）：**只显示排名第一的分类，且置信度必须 > 50%**；
  `平静` 不显示；≤50% 一律不显示（例如 34% 的悲伤、75% 的平静都不出现在大屏）。
  悬浮提示包含：
  排名（`悲伤 99% ＞ 焦虑 0% ＞ 愤怒 0%`）、依据（音高显著降低…）、四维偏离、偏离分、免责声明。
- 免责声明口径不变：**仅供参考、需人工复核、不自动报警、不是结论**。

## 4.3 上线步骤（.156 中心机 + .142 判断机）

1. 拉代码；确认 `sy_data/` 目录存在且 edge / portal 的运行用户可写；
   旧 `data/emotion_baselines` 会在首次访问时自动迁移（也可手工 `mv`）。
2. 执行 `psql "$WSCF_PORTAL_DSN" -v ON_ERROR_STOP=1 -f app/portal/sql/migrate_v3.sql`
   （portal 与 ingest 启动时也会自动 `ADD COLUMN IF NOT EXISTS` 兜底）。
3. 重启 `wscf-api`（.142）、`wscf-portal-admin` / `wscf-portal-screen` / `wscf-portal-ingest` 与 `wscf-edge`（.156）
   （SQLite 的 `transcripts.emotion_detail` 由 `app/db.py` 启动时自动补列，user_version 9→10）。
4. 前端重新构建/发布：`cd web && pnpm build`；8502 的 `web-dist/screen`、8501 的 `web-dist/admin` 同步更新。
5. 验证：设备管理页给一台设备导入档案 → 该设备说一段 → 大屏消息卡出现「悲伤 xx%」徽标。

> **2026-12-04 已部署到当时的中心机 192.168.1.142**（迁移前记录；服务重启 4 个、PG 迁移 v3、SQLite v10），
> 线上验收 17 项全过：设备 DV-008 的 `node_id` 由 `192.168.1.100` 对齐为固件上报值
> `cell-07-bed-01`，并从档案 `ycy` 导入基线（7 段，quality=ok，落在
> `sy_data/emotion_baselines/4a41fb4b….json`）；注入测试事件后 SQLite/PG/大屏接口
> 均出现 `emotion_detail`（平静 75%、悲伤 34% + 依据）。备份在 `~/wscf/.deploy_backup/20261204-135020/`。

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

- 基线：`cell-07-bed-01` 通过 /live 校准 5×4s（quality=ok），文件写入 `sy_data/emotion_baselines/`；
- 注入 high/low 音频 → SQLite transcripts：`亢奋 7.59` / `低落 4.92`；单次偏离 clue 级别 L3，窗口内多次偏离可升 L1（实测「窗口内多次声学偏离，按一级线索留档」）；
- 8501 犯人详情显示「偏离·亢奋 7.9」「偏离·低落 4.9」；8502 大屏消息/犯人卡片显示偏离徽标；旧英文情绪标签不渲染；
- 旧 emotion2vec：模型页标记「已停用」，pipeline 默认不加载模型（`WSCF_EMOTION_MODE=legacy` 可回退）；
- 麦克风：/live 需 127.0.0.1/localhost 或 HTTPS；局域网 HTTP 会提示并可用「上传 WAV 测试」兜底。
