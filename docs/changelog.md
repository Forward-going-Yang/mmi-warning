> 历史档案：仅记录当时决策，不代表当前实现；当前实现以 docs/README.md 为准。

# 变更记录

按时间倒序记录每次提交解决了什么、验证了什么。详细设计见 [docs/](.) 下各文档。

> 历史记录：条目按当时拓扑记录（.142 中心 / .164 边缘 / SQLite 主库）。当前口径见 [deployment.md](deployment.md) §0：边缘+PG+portal 在 .156，判级+vLLM 在 .142；唯一 PostgreSQL，SQLite 为过渡写库（P4 移除）；传感器相关已删除。

---

### 情绪倾向上大屏 + 设备基准线管理 + 数据根迁 sy_data（2026-12-04）

- **数据根**：基准线与 Demo 档案统一放项目下 `sy_data/`（emotion_baselines / emotion_demo），旧 `data/` 下的数据首次启动自动迁移；`.gitignore` 只放行 `sy_data/README.md`；
- **流水线**：新增 `app.emotion_profile.build_detail()`，每段有基线的音频产出五分类倾向 JSON（primary/confidence/ranking/evidence/dims/deviation/level），失败不影响判级；
- **存储**：SQLite `transcripts.emotion_detail`（v10，启动自动补列）+ PG `message.emotion_detail JSONB`（`migrate_v3.sql`，portal 启动也会 ALTER 兜底）；ingest 原样同步；
- **设备管理页（8501）**：设备表新增「基准线」列 + 查看/校准/删除；校准支持「从 Demo 档案导入」与「上传 1~10 段 WAV」；设备 ↔ 基线严格 1:1（key=device.node_id）；
- **大屏（8502）**：消息卡新增一行情绪徽标「悲伤 99%」（愤怒橙红/喜悦金黄/悲伤蓝/焦虑紫），悬浮显示排名 `悲伤 99% ＞ 焦虑 0% ＞ 愤怒 0%`、依据、四维偏离、免责声明；
  展示门槛（2026-12-04 用户口径）：**只显示排名第一的分类，置信度 >50% 才显示，`平静` 不显示**（shouldDisplayTendency，8 项单测覆盖 50% 边界，含 60/50/49.9 三档）；
- **接口**：新增 `GET/PUT/DELETE /api/devices/{id}/baseline`、`GET /api/devices/baseline-profiles`；`GET /api/devices` 每行附带 `baseline` 摘要；
- **测试**：新增 `scripts/test_emotion_integration.py`（32 项：build_detail / SQLite 迁移 / ingest SQL / 存储迁移 / 设备页辅助 / 设备基线接口 / portal 映射 / 端到端）；
- **已部署中心机 192.168.1.142（2026-12-04 13:50）**：PG migrate_v3 + SQLite v10 + 4 服务重启 + 前端 web-dist 替换，线上验收 17 项通过；
  DV-008 的 node_id 对齐为 `cell-07-bed-01` 并导入 `ycy` 基线（7 段 ok），注入事件后大屏接口可见「悲伤 34% + 依据」。

---

### 情绪 Demo 与四维画像：emotion_profile + 本机录音 Demo（2026-12-04）

- 新增 `app/emotion_profile.py`：四维（音高/语速/音量/语调）画像 + 情绪倾向规则（愤怒/喜悦/悲伤/焦虑/平静），只依赖 numpy，纯 CPU；
- 新增 `scripts/emotion_demo.py`：录音→建基线→测试的交互 Demo，支持静音检测、WAV 导入、合成音频自检（`--selftest`）、样本列表/删除/重录/暂停；
- 板子固件新增 `GET /record?seconds=N`：ESP32 上电联网后即可无线取 WAV（分块返回 base64 PCM，与流式同一增益口径），采基线不必插 USB；详见 [../firmware/README.md](../firmware/README.md) §4.1；
- Demo 支持**多档案**（profiles/<名字>/）：每人一套样本+基线，可新建/切换/改名/删除/导出/导入（JSON，可选打包 WAV），旧布局首次运行自动迁移到 profiles/default；详见 [emotion-demo.md](emotion-demo.md) §4.1；
- 修复：切换/新建到「没有基线」的档案后仍停留在测试模式，导致 f / 回车只打分不入库（表现为"板子录到了但列表还是空"）；现在会自动回到采集模式，测试阶段的 a 也会先问本机麦还是板子；新增对应回归测试；
- 新增 `scripts/run_emotion_demo.sh`：自动挑选带 numpy 的解释器；
- 文档：新增 [emotion-demo.md](emotion-demo.md)；修正 [emotion-baseline.md](emotion-baseline.md)、[capability-boundary.md](capability-boundary.md) 中过时的情绪口径（warn 5.0 / alarm 7.0、方向 ±2.0）。

---

### 分级与采集调整：L3=偏离、正常白字、边缘 5s 静音合并、/live 连续 VAD（2026-12-03）

- L3 语义改为「只有个人基线偏离」：每次偏离 +2 分并出 L3（绿），窗口内 5 次（或与 L2 词合计跨 10 分）升 L1；正常不建 clue；
- portal message：普通转写 level=NULL（白字、无级别徽标），偏离转写 level=3/声学偏离；L1/L2 关键词规则不变；
- 边缘采集不再逐片 4s 上报：按节点 VAD 合并整句，连续安静 5s 收尾、回听 0.8s、最长 30s；阈值 silence_abs_db=-35、speech_prob_min=0.45、open_db=12，节点 PCM 80Hz 高通；
- /live 页面改连续 VAD（200ms 起录 / 5s 静音断句 / 回听 0.5s / 最长 30s），不再 4s 切片；
- 中心实测：单次偏离 L3，累计 5 次 L1；正常话 level=NULL 白字；边缘合并后整句送中心。

---

### 情绪模块替换：基线偏离接入流水线、/live 持久化、双端展示（2026-12-03）

- 旧 emotion2vec 保留代码但停用（默认 baseline 模式不加载模型，WSCF_EMOTION_MODE=legacy 可回退）；
- 新增 app/emotion_store.py：/live 校准的基线持久化到 data/emotion_baselines/，pipeline 按 node_id 读取；
- pipeline 每段音频算「偏离分 + F0 主导方向」，三态 亢奋/低落/正常 写入 transcripts 的 emotion_label/emotion_score（复用现有列）；
- 基线偏离作为声学辅助证据参与判级（warn/alarm 最多把 L3 托到 L2，不单独定 L1）；
- portal message API 增加 emotion_score 返回；8501 犯人详情与 8502 大屏消息/犯人卡片展示「偏离·亢奋/低落/正常」；
- 契约：[emotion-baseline-integration.md](emotion-baseline-integration.md)。
- 上线验证（中心机）：cell-07-bed-01 基线 quality=ok；注入 high/low 后 transcripts 亢奋 7.88 / 低落 4.92，clue summary「声学偏离」，L3；8501 犯人详情与 8502 大屏显示偏离徽标；旧 emotion2vec 模型页标记已停用。

---

### 情绪基线试点归档：目标收敛为「偏离 + 亢奋/低落」（2026-12-03）

- 试点数据：normal2 建基线（32 段），high 6 / low 8 验证；方向判定 11/14（≈79%），F0 中位数与起伏最有效；
- 结论：不做情绪分类/细分类别；输出简化为「偏离正常水平 + 偏高/偏低」，前端只标 **亢奋 / 低落 / 正常**；
- 已知边界：仅同人同设备；他人/换 session/噪声会误报；不能判断正负效价与语义语气；语速只能粗略估计；
- 归档文档：[emotion-baseline-pilot.md](emotion-baseline-pilot.md)；试点产物在本地 `test-data/emotion/demo/`（gitignore）。

---

### 情绪分析改走「个人基线偏离」：M1 离线模块完成（2026-12-02）

**背景**：现网 emotion2vec+ 在本场景无判别力（TTS 高危/正常分布一样、倒放仍判 happy、生产库 24 条情绪证据负性为 0）。
改为主路线「个人基线偏离（纯 DSP+统计，CPU）+ 文本语境复核（现有 Qwen）」，categorical 情绪只做弱辅助。

**M1 交付（不接 pipeline）**：
- `app/emotion_baseline.py`（1364 行，仅 numpy+stdlib）：WAV 读取→12 项声学/韵律特征（能量、有声比、停顿、F0、音节率、频谱质心等）→质量门控（时长/有声比/削波/SNR）→按节点（设备/犯人）建 median+MAD 基线→稳健 z 偏离评分（deviation/direction/level）；SQLite 表 `emotion_baseline`；CLI：enroll/score/eval/list。
- `scripts/test_emotion_baseline.py`（944 行）：合成数据自测 **110 项全 PASS**；demo 冒烟 anomaly deviation=3.968/alarm；真实监室片段冒烟（40 段正常建基线、20 段留存 0% 误报、注入喊叫 4/4 alarm，注意异常音频是 TTS 域不同，只作链路冒烟不作为准确率）。
- [docs/emotion-baseline.md](emotion-baseline.md)：特征/门控/基线/阈值理由/已知局限/M2 接入建议。

**已知局限**：伪装平静/抑制时声学偏离可能很低（需文本路兜底）；真实多人/混响下 F0 噪声大；2.5/3.5 阈值未用现场数据标定；长期声音漂移需滚动更新。
**下一步**：等现场标注样本（每人 20~30 段正常 + 6 类状态各 3~5 段）做 eval 标定；通过后 M2 接入 pipeline，作为辅助证据（warn 0.4 / alarm 0.6，不单独升 L1，默认关闭灰度）。

---

### 技术文档与健康检查同步 Portal（2026-12-02）

- [tech-stack.md](tech-stack.md)：中心技术栈补 Portal 后端/PostgreSQL/前端栈（React+AntD+TanStack Query），内存预算补 portal 实测（uvicorn ×3 + PG 约 0.4 GB），MVP/正式版差异更新。
- [architecture.md](architecture.md)：部署拓扑与数据流加入 portal 三组件 + PostgreSQL；新增 §4.1 Portal；约束补 C-07（portal 只读流水线库）/C-08（PG 仅本机）。
- [data-model.md](data-model.md)：新增 §6 PostgreSQL portal 库（11 表、1:1/软删/部分唯一索引/双键映射）。
- [health-check.md](health-check.md) + `scripts/health_check.sh`：新增 Portal 检查段 —— 8501 health/登录、6 模型状态（force）、8502 screen/state、systemd 四单元、pg_isready；支持 WSCF_PORTAL_ADMIN/SCREEN 覆盖地址。
- [verification.md](verification.md)：新增 P5 Portal 验收矩阵（V5-01~V5-12，全部通过）。

---

### Portal v2：四模块真实 CRUD + 设备 IP/1:1 + 模型页点击上线（2026-12-02）

**模型上线页**：打开时 6 张卡全部红色「未上线」，不自动探测/轮询；点单卡「上线」或顶部「一键上线」才播放检测动画（≥1.2 秒），
调 `/api/models/status?force=1` 跳过 3 秒缓存强制探测：服务在跑 → 绿色「已上线」，否则红色「上线失败」+ 原因可重试。
中心机实测「一键上线」6/6 变绿（GPU 77%）。

**设备管理**：设备统一为拾音终端；`device` 表新增 `ip_address` / `deleted_at`；一台设备 ↔ 一名犯人（部分唯一索引强制 1:1）；
新增设备/修改 IP 自动令 `node_id = ip_address`（DV-001~003 保留历史 `node_id` 不破坏现有硬件），ingest 按双键解析；
支持新增/编辑/删除（软删）/绑定犯人；SN/IP 未删除内唯一，非法 IP→400、重复→409、1:1 冲突→409。

**其它模块**：狱警/监区/犯人全部增删改查（软删 + `audit_log` + 仅 root/leader 可写）；删除监区有引用 409 `E_AREA_IN_USE`，
删除仍绑设备的犯人 409 `E_INMATE_HAS_DEVICE`；前端对应新增表单弹窗与操作列。

**数据链路修正**：设备在线状态改为按 `message.device_id` 统计（原按 node_id 会导致「IP 作节点标识」的设备始终显示离线）；
`risk_dir=none` 的 L1/L2 线索分类改为「言语关键词」（原显示「语境留档」）。

**验证**：本地 108 项后端断言通过；中心机部署后注入真实 WAV（`node_id=192.168.1.101`）→ 转写「救命啊，别打了，快来人，求求你们别打了。」
→ L1 线索 → 大屏 L1 红色消息、设备在线、映射张某某（DV-001）。验证后已清空测试 message/verdict（0 条），基础数据保留可编辑。
截图：[模型默认未上线](screenshots/portal-models-default.png)、[一键上线后](screenshots/portal-admin-models.png)、[设备管理](screenshots/portal-devices.png)、[大屏真实消息](screenshots/portal-screen.png)。

---

### 前后端分离：监所管理 Portal 上线（后台 8501 + 大屏 8502 + PostgreSQL）（2026-12-02）

原 Streamlit 值班看板（8501）是单进程单页，无法承载「模型上线 + 狱警/监区/犯人/设备四级管理 + 三栏大屏」。
本期按 [tech-stack.md](tech-stack.md) 的正式版选型落地前后端分离 Portal；**原 wscf-api(8080)、vllm(8000)、数据流水线不改动**，旧 Streamlit 看板停用（单元保留可回滚）。
接口契约见 [portal-api.md](portal-api.md)，部署运维见 [portal.md](portal.md)。

| 部分 | 内容 |
|---|---|
| 后端 `app/portal/` | FastAPI + psycopg3/PostgreSQL：登录（只读 SQLite users + 复用 JWT 密钥）、模型状态探测（center `/v1/health` + edge `/health` + `nvidia-smi`）、狱警/监区/犯人/设备查询与改绑、大屏 `/api/screen/state`（ETag 304）/ `read`；`ingest` worker 只读 SQLite 增量同步 transcripts/clues/rules → PG message/verdict/slang |
| 前端 `web/` | pnpm workspace：`apps/admin`（React 18 + TS + Vite + Ant Design 5 + TanStack Query：模型上线动画 + 4 个管理页「狱警→监区→犯人→设备」逐级下钻 + 设备改绑）、`apps/screen`（三栏大屏：犯人卡/绑定设备/未读气泡、L1 红加粗 L2 黄加粗 L3 绿、黑话下划线+玫红释义、24h 秒级时钟、三级判断倒序、面板级全屏/Document PiP/页内浮窗降级）、`packages/shared`（类型/配色/API 客户端） |
| 数据库 | 新库 `wscf_portal`（中心机 127.0.0.1:5432）：prison_area / staff / staff_area / inmate / device / message / verdict / slang / model_service / ingest_state / audit_log，共 11 张表 |
| 部署 | systemd 三单元 `wscf-portal-admin`(8501) / `wscf-portal-screen`(8502) / `wscf-portal-ingest`；ufw 内网放行 8502；`scripts/portal/install_center.sh` 一键装 PG/建库/装单元/切端口；前端 dist 与 git bundle 分开分发 |

**中心机验证（2026-12-02 14:11）**：三个服务 active、postgresql active、wscf-console 已停用；8501/8502 均返回 SPA 与 API；
`scripts/portal/smoke_test.sh` 全绿（登录/模型/狱警/监区/犯人/设备/大屏 state/ETag 304）；
模型页 6/6 全部就绪（llm/asr/emotion/vector/kws/aed），GPU RTX 5060 6136/8151 MiB；
ingest 首次回填 6 条转写 + 2 条线索、17 条黑话词条；大屏数据 36 条消息 / 7 条判断、L1/L2/L3 三档齐全。
本地 Playwright 截图核对：[后台模型页](screenshots/portal-admin-models.png)、[大屏](screenshots/portal-screen.png)；device 改绑 root 成功 / officer 403。

---

### 演示大屏 C 栏重做 + 情绪口径 B1（2026-11-30）

**C 栏**：从「只显示 12 条 L1」改为「按节点切换 + L1/L2/L3 + 级别/类别筛选 + 查看详情 + 确认」，
并加「近 6 小时 / 近 24 小时」切换（24h 放宽限额：单节点 L1 40、全页 L1 80、总 150）。
分类六桶按 24h 数据校准：risk_dir 优先（自杀/暴力/自伤），其次情绪异动、言语关键词、语境留档；
不再使用 demo_kw1/demo_kw2（实测 kw2 恒 0、kw1 漏标 62%）。详情改成按需接口 `/demo/api/clues/{id}`。
实测：6h 65 条 / 27.7KB、24h 88 条 / 37.4KB，接口直调 2.9ms / 9.1ms。

**情绪口径 B1**：演示计分只认 `angry`/`fearful`（`DEMO_EMO_ESCALATE_LABELS`），
`sad`/`disgusted` 不再计分（仍写转写、仍作证据展示）。依据：0.85 阈值下可计分 18 条里有 17 条是 sad，
且全是"我一直以为你睡了呢。""不是。"这类日常对话，阈值砍不掉。
分值口径不变（2 分/次、5 次=10 分 → L1），重置率验证：重启后一段时间内 sad 转写 0 条情绪线索。

### 演示大屏整页空白修复（2026-11-30）

现象：`http://192.168.1.142:8080/demo/` 能打开但三栏全空，连"暂无节点/等待语音"占位都没有；
刷新无任何网络请求。

根因（三个独立排查一致）：`app/demo_console.py` 的确认按钮在 **Python 三引号字符串**里写了反斜杠引号，
Python 求值后变成 `ack('' + clue_id + '')`，落在 JS 模板表达式里造成相邻字符串字面量 →
浏览器解析整段 `<script>` 失败（`SyntaxError: Missing } in template expression`）→ `refresh()` 从未执行 →
**一个请求都没发**。后端 `/demo/api/state` 一直是 200 且返回 slots=11/transcripts=12/alerts=12，数据是有的。

| 修复 | 说明 |
|---|---|
| 按钮改 `data-clue` + `this.dataset.clue` | 彻底避开引号嵌套，`node --check` 通过 |
| fetch 失败不再静默 | 页面顶部显示"数据加载失败：…"，空白屏不再无解释 |
| A 栏改以 `config/demo_nodes.json` 为底稿 | 无线索节点也显示；过滤 kw2-test/api-test 等未映射测试节点；last_seen 参考 transcripts |
| 删除死代码 | 每次刷新对最近 200 条线索各查一次库（2 秒一轮）已移除 |
| B 栏文档对齐 | 数据源写清是 `transcripts` 表，不是"线索证据里的转写" |
| 8600 独立进程重启 | 旧进程 schema 8 ↔ 库 schema 9，`/api/state` 曾 500 |

验证：线上页面取回后 `node --check` exit 0；`/demo/api/state` 返回 3 个映射节点（张某某/李某某/演示犯人）+
12 条转写 + L1 预警；8600 同样恢复 200。

### 大屏文案去「演示/记分」黑话（2026-11-30）

用户反馈卡片显示「演示记分：本次 +0（一级词 0…）」看不懂、现场没有"演示模式"一说。

| 项 | 改为 |
|---|---|
| 卡片/详情摘要 | 「命中一级关键词「救命」，按一级线索推送。」「命中影视语境词「电影」，按三级线索留档。」「识别到负面情绪（愤怒 0.93），按三级线索留档。」等 |
| 证据文案 | 影视 → context/nonlive；短语 → context/phrase，proposition 同样用业务话术 |
| 分类 | 新增「影视语境」「短语留档」，优先于 risk_dir/关键词，不再落到「言语关键词」 |
| 详情页 | 去掉「得分」字段（API 不再返回 demo_score） |
| 历史数据 | 2155 条旧线索的 chair_summary 已批量重写为业务口吻（DB 备份 `wscf.db.bak-copy-*`） |

判定逻辑、级别、内部记分字段（demo_*）均未改动，只是不再对用户展示。

### 大屏 C 栏：按确认状态排序 + L2/L3 只查看（2026-11-30）

| 项 | 行为 |
|---|---|
| L1 | 按确认状态排序：**未确认在前（时间倒序）**，已确认统一收进「L1 已确认（N）」折叠区（默认收起，时间倒序） |
| L2 / L3 | 混合按时间倒序；**只有「查看」，没有「确认」** |
| 确认 | 只有 L1 待确认卡有「确认」；确认后该条移入已确认折叠区 |
| 接口 | alerts 新增 `acked` 布尔；排序 key `(level, acked, -ts)`；L1 选样优先保留未确认（已确认过多时先丢最早的已确认） |
| 性能 | `_node_map()` 加 5 秒内存缓存；仍固定 3 条 SQL/次轮询（list_clues + 批量 JOIN + transcripts） |

单测/自检：DOM stub 24 条断言 + 后端合成库排序/限额断言全 PASS；6h/24h payload 31.8 KB / 43.7 KB。

### 短语交替 L3 + 大屏 B 栏去情绪标签（2026-11-30）

| 项 | 行为 |
|---|---|
| 短语交替 | 转写出现 `force_l3_phrases`（默认「好无聊啊我想走了」）时，同一节点 300 s 窗口内 **奇数次出 L3、偶数次忽略**（不建线索、只留转写）；L3 记 0 分、不推送、不参与升级；影视语境优先 |
| 统计口径 | 用 `db.count_transcripts_since(node, since, phrase)` 数转写条数（含本次），LIKE 已转义 |
| 大屏 B 栏 | 实时转写只显示「节点 · 时间 + 文本」，去掉情绪标签 chip（payload 仍保留 emotion 字段以兼容） |

匹配前做标点/空白归一化（ASR 输出「好无聊啊，我想走了。」也能命中），交替计数同样按归一化口径
（`db.list_transcript_texts_since` 取窗口文本后在 Python 侧比对，绕开 SQL LIKE 无法忽略标点的问题）。

单测新增 13 条短语断言 + 6 条交替计数（临时 sqlite）+ 5 条归一化断言，共 123 条全绿。

### 影视语境强制 L3（2026-11-30）

口径：**转写里只要检测到「电影」或「电视剧」，整条一律按 L3 处理**（只留档）。

| 项 | 行为 |
|---|---|
| 定级 | 覆盖记分/硬信号/语义兜底结果，固定 L3；demo 与非 demo 都生效 |
| 计分 | `demo_score/demo_kw1/demo_kw2/demo_emo` 全 0，**不参与情绪窗口与 5 次升 L1** |
| 升级 | 不参与累计积分；跳过时段修正与黑话时段升级 |
| 推送 | L3 不进推送路由，不推手机、不触发声光 |
| 证据 | 仍保留命中的关键词/硬信号证据 + 一条 `context/nonlive` 说明，便于审计"本来会报警的原因" |
| 配置 | `grading.force_l3_markers: [电影, 电视剧]`（可扩展） |

单测新增 12 条（命中/未命中/空文本/自定义 markers/顺序去重）。

### 推送口径：L2 不推手机 + 不再补发历史未签收（2026-11-30）

按要求收敛演示推送行为：

| 项 | 行为 |
|---|---|
| L2/L3 | **不推手机**：默认路由矩阵本就 L2=[]/L3=[]，本次再加显式兜底——`_notify` 里 `level != 1` 直接返回；即使 `config.push.routes` 误配 L2 也只记 warning 不推送 |
| 历史补发 | **WS 连上不再补发 pending**：新增 `push.replay_on_connect`（默认 `false`），`/v1/push/stream` 建连时按开关决定是否 `send_pending`；关闭时日志打「跳过历史未签收补发」 |
| APK 侧 | 删除连接后 `/v1/push/pending` 补拉与补弹；只对 `level==1` 弹通知/播报，L2/L3 收到也忽略 |
| 签收 | 不变：通知栏签收/忽略 + 详情页签收，仍走 `POST /v1/push/{id}/ack` |

代价：手机上不再能补看未签收的旧 L1；需要补看时临时把 `push.replay_on_connect` 设 true 并重启中心。

### 安卓 APK 重做：去登录页 + 固定单一身份 + 只保留收通知/签收（2026-11-30）

现象："装了 APK 收不到消息"，同时用户要求不要登录页、只保留一个身份、只要收通知+签收。

根因（中心日志实锤，不是构建问题）：APK 登录的是示例账号 900001（role=command_center），
而 L1 只投 `duty_officer` → 手机 WS 明明在线（`WS 连接建立 staff=900001`、重连补发 9 条），
但投递名单里从来没有它（`推送无人接收 … staff=900003,api-test-01,…`）。次因：通知权限只申请一次、
装完不点按钮前台服务不启动。

| 改动 | 说明 |
|---|---|
| 去登录页 | Manifest 启动入口改 MainActivity（exported=true），删除 LoginActivity/LoginApi/StaffApi/activity_login.xml |
| 固定单一身份 | staff_id=900003（值班民警 duty_officer，在岗），页面只显示一张身份卡 |
| 免登录鉴权 | 所有 REST 统一带 `X-Service-Token: wscf-service-local`（中心 auth_guard 旁路）；WS 仍用永不过期的 device token |
| 首启强制重注册 | `adoptDemoIdentity()`：身份不是 900003 / token 为空 / 缺版本标记 → 清旧 token 与 device_id，重新 `/v1/devices/register`（否则会继续以 900001 连 WS） |
| 收通知 + 签收 | 系统通知 → 详情页 → 签收；通知栏签收/忽略保留；WS 4401 改为自动重注册重连（最多 3 次） |
| UI 精简 | 身份卡、连接状态、设备 ID/令牌、通知权限、重新注册排障按钮；删除人员登记/角色下拉/服务器与人员ID输入/启停/退出登录 |
| 构建 | 6,251,495 B，sha256 `a228c67d…81d5`，Gradle 8.7 / AGP 8.5.2 / JDK17 / SDK34，`apksigner` 校验通过 |

已知风险：APK 内置 service token（局域网演示妥协）；固定身份下多台手机共享同一身份、签收记录无法区分设备；
重连会补弹历史未签收 L1（进程内按 push_id 去重，重启会再弹）。

## 2026-11-30 · 情绪阈值回到 0.85（流式采集下的误报收敛）

节点改成每 4 秒持续上传后，情绪样本量涨了一个量级：实测 0.7 门槛下，正常对话被 emotion2vec
判成 `sad/fearful` 并计分（"我也要睡觉了。"→fearful 0.857、"是他们两点。"→sad 0.78），
300 秒窗口 5 段（约 20 秒）就凑出一次 L1 推送（C-002198）。

| 改动 | 值 |
|---|---|
| `DEMO_EMO_MIN_SCORE` | 0.7 → **0.85**（`grading.demo_emotion_min_score` 仍可现场覆盖） |
| 文档 | `scoring.md` / `demo-mode.md` / `config.yaml.example` 同步；单测断言改为 0.85 |

权衡：宁可少报——0.85 下日常对话基本不计分，真实哭喊/喊叫（高唤醒负性）仍能过阈。

## 2026-11-30 · 节点流式采集 + 边缘门控（修"不触发 / 不命中"）

现象：节点在跑、边缘也收到并上报，但一小时只触发 24 次、上传片段 KWS/AED 全 0 命中，
中心只剩"噪声 → 情绪 → L3"；演示大屏看着像死链。

根因（均经现场取证）：

| 层 | 根因 |
|---|---|
| 节点 | 只在本地能量触发后发 4 s，门限 `max(-40 dBFS, 底噪+10 dB)` 高于现场语音电平（原始 RMS ≈ −45）；AGC 把底噪也拉到 −20 dBFS；录制期间环形缓冲不更新 |
| 边缘 | 未命中片段在 `defer` 分支既不续传也不上报；`edge.yaml.example` 重复 `ingest:` 键让 `report_all` 静默失效；AED 0.35 与中心 0.5 之间是死区；`top_k` 先截断再映射会丢合格类 |
| 中心 | demo 分支覆盖硬信号/声学事件（`打人了/出人命/自残` 0 分丢线索）；只扫 77 个硬信号词，二级词 56 条只覆盖 3 条；`demo_mode=false` 时 `NameError`；情绪门槛 0.85 挡真人放过噪声 |

修复与决策见 [ADR-0011](adr/0011-edge-gating-streaming.md)，要点：

| 改动 | 内容 |
|---|---|
| 节点固件 `xiao-node-0.3` | `STREAM_MODE=1` 持续分片（4 s/片）、固定增益不做 AGC、`energy_db` 报增益前电平、断网入队等待、`trigger_hint` 仅提示；`STREAM_MODE=0` 保留并降门限到 −55/底噪+6 |
| 边缘三分类门控 | `keyword`/`acoustic`/`segment`（有人声）/`drop`（静音）；KWS 用「本片+前片尾 2 s」重叠窗并跨窗去重；AED 补 `Speech` 概率当 VAD；阈值对齐 0.5；长片段首尾双窗 |
| 中心定级 | 硬信号直通 L1、强声学只到 L2，与记分/语义取最严重者；中心自己扫 233 条两级词表；情绪计分要求 `speech_prob ≥ 0.3` 且阈值降到 0.7；情绪分只记在纯情绪线索；`demo_mode=false` 变量初始化；等级表按 base_dir 解析并在缺失时报错 |
| 可观测性 | `errors` 随结果返回；`events.payload` 剥掉 base64 音频（防 DB 膨胀）；推送按 `(clue_id,target)` 幂等，无人在岗也落 pending 供重连补偿 |

验证：`test_grading_rules.py` 全绿（新增 15 条断言）；固件两种模式均编译通过
（`STREAM_MODE=1` 1121368 B / `STREAM_MODE=0` 1124304 B）；`edge.yaml.example` 单 `ingest:` 段解析出全部 11 个键。

---

## 2026-11-29 · 演示重构、健康检查、漏判修复

### 去掉情绪计分冷却（2026-11-30）

按要求移除此前自行加入的「同节点 60 秒内情绪只计一次」限制：

- 每段负面情绪都 +2 分，不再冷却；窗口内第 5 次累计 10 → L1
- 情绪计分仍保留两条底线：白名单负性情绪（愤怒/恐惧/低落/厌恶）+ 置信度 ≥0.85
- 删除 `DEMO_EMO_COOLDOWN_MS`、`db.sum_emo_since()` 及文档中的冷却描述

实测：情绪-only 音频 5 段（模型判非负性/低于阈值时不计分，仅转写）；
关键词音频仍按一级词 10 分 → L1。单测 8/0/1 通过。

### 修复边缘回放掩盖真实节点（2026-11-29）

现象：对着节点喊「杀人了」边缘一直报未命中，中心转写永远是同一句演示台词。

根因：边缘 `audio.source: file`，主进程在无限循环回放本地演示音频；节点上传虽进了 `wscf-edge-ingest`，
但中心被回放的假音频刷屏，真实音频的转写看不出来。

| 修复 | 说明 |
|---|---|
| 新增 `audio.source: none` | 关闭本地回放/采集，只收节点 HTTP 上传；当前演示已切 none |
| 验证 | 真实「有没有人，杀人了」音频 → 中心转写「我靠，有没有人啊，杀人了」→ **L1**（一级词 10 分） |
| 文档 | demo-mode.md §10 说明三种数据源与关键词匹配位置 |

### 记分防误报修正 + 实测（2026-11-29）

真音频实测发现两个问题：情绪分几乎每段都加、且高分窗口会把普通片段连坐升级。

| 修正 | 说明 |
|---|---|
| 情绪计分加严 | 需 score≥0.85 且为负性情绪；同节点 60 秒内只计一次 |
| 分类累计 | 新增 demo_kw1/demo_kw2/demo_emo 三列（schema v9）；2026-11-30 起二级关键词与情绪改同池累计（跨 10 分升 L1） |
| 0 分不出线索 | 普通片段/非负面情绪只存转写 |
| L1 规则不变 | 一级词每次命中 L1；二级词窗口第 2 次 L1；情绪第 5 次 L1 |

实测（真实音频过边缘 KWS + 上报 + 中心）：

| 音频 | 边缘 KWS | 中心结果 |
|---|---|---|
| 「有没有人，杀人了」 | 命中 杀人了/有没有人，reported=1 | L1（一级词 10 分） |
| 普通对话 | 无命中，reported=1 | 不出线索，仅转写 |

顺带修复：clues 插入占位符少一个导致的 500（22 values for 23 columns）。全套 8/0/1 通过。

### 演示定级改为加分制（2026-11-29）

| 证据 | 分值 | 触发 |
|---|---|---|
| 一级关键词 | **10** | 单次命中即满 10 → L1 推送 |
| 二级关键词 | **5** | 两次累计 10 → L1；单次 → L2 留档 |
| 负面情绪 | **2** | 五次累计 10 → L1；单次 → L3 留档 |

窗口默认 300 秒；累计 ≥10 → L1，5–9 → L2，2–4 → L3，<2 → 只存转写。

实现细节：同词去重；一级关键词每次命中都推送；二级/情绪只在跨过 10 分时推一次，避免重复告警；
语义两员以上支持 → 至少 L2 兜底。

实测：L2 首条 L2、第二条 10 分 L1；L1 词直接 L1；普通片段无数索。单测含 4 条记分断言，全套 8/0/1 通过。

### 演示模式保留语义检测（2026-11-29）

反馈：演示也需要语义检测，不能关 LLM。

| 改动 | 说明 |
|---|---|
| 开启 LLM | 中心 `grading.demo_use_llm: true`；实测单条研判 **1.34 秒**，边缘队列 `queue_depth=0 dropped=0`，5.4 秒节奏无积压 |
| 语义参与定级 | 三员语义 **3 票支持 → L1**；**2 票 → L2**；与关键词/情绪规则叠加（取最高） |
| 生产模式 | 原本就有语义投票，不变 |

文档：demo-mode.md 更新 L1/L2 规则表与大屏/看板地址。

### 演示分级细化：L3 只收负面情绪 + 命中打包 + 语义开关（2026-11-29）

| 项 | 行为 |
|---|---|
| L3 准入 | 只接受负面情绪（angry/fearful/sad/disgusted，score≥0.5）；普通片段/非负面情绪**只写 transcripts 表，不出线索** |
| 情绪高频 | 300 秒内**带情绪证据的 L3** ≥5 次 → 当前线索升 L1，并把窗口内各次命中（时间+转写）**打包进证据**推送狱警 |
| 语义 | 演示模式默认跳过 LLM（保 5 秒级实时）；新增 `grading.demo_use_llm` 可恢复三员语义投票 |
| 数据 | schema v7 新增 `transcripts` 表（全量转写，供大屏 B 区） |

实测：普通片段 25 秒内 **不再新增线索**（clues 不变），transcripts 持续增长；
关键词 L1/L2 仍分别出 L1/L2 线索；大屏 B 区正常显示转写+情绪标签。
全套 8/0/1 通过。

### 演示分级重构 + 三栏大屏（2026-11-29）

按演示要求重构分级与展示链路：

| 项 | 内容 |
|---|---|
| L1 | 关键词一级/硬信号，或**情绪 300 秒内 ≥5 次**；留档 + 推送狱警（单一身份） |
| L2 | 关键词二级；仅留档不推送 |
| L3 | 其余（含仅情绪）；留档 |
| 边缘 | `report_all=true` 全量上报 + `upload_audio=true` 带音频 + 关闭续传挂起 |
| 推送 | L1 只推 duty_officer，关闭超时升级/专项路由 |
| 前端 | 新增 **8600 演示大屏**（A 犯人/节点 · B 实时转写 · C 预警与确认，两条竖线三栏，无鉴权） |
| 文档 | `docs/demo-mode.md`，健康检查增加 8600 检查 |

验证：救命→L1；别推我/我受不了了/放过我→L2；segment→L3；边缘每 5.4s 全量上报、前端转写/预警正常。

待办：APK 按单一狱警身份重构（只收 L1）。

### 自杀意念漏判修复（2026-11-29）

实测线索：转写「…有点感觉想走了，没有活下去的必要了…」被判 **L3 low**（0 支持 / 1 反对 / 2 弃权）。

| 层 | 根因 | 修复 |
|---|---|---|
| 词表 | 委婉表达不在词表 | 硬信号加「没有活下去的必要/没活着的必要/没活下去的理由」；弱意图 L2 加「想走了/活着没意思/不如死了」 |
| LLM | 一个判「转述」、一个判「ASR 乱码」 | 提示词加委婉表达少样本；乱码判定从严；无明确标记不得判转述 |
| 边缘 | 「你敢」未获转写印证 | 证据标注「仅边缘单路」，可靠性 0.6→0.45 |

验证：原转写重跑 → **L1 high**（C-000192）；「想走了回家」不触发；43 条评测集含规则 1.0/1.0/1.0。

新增单测 6 条，全套 8/0/1 通过。

### 11-29 新发现修复 + APK 构建（2026-11-29）

| # | 问题 | 修复 |
|---|---|---|
| 1 | **设备注册不校验登录身份**（任何人填别人 staff_id 可冒领推送） | 注册接口绑定登录身份：与 JWT staff_id 不一致返回 403；服务令牌保留手填 |
| 2 | App 登录后 staff_id 用警号猜，不用 JWT 返回值 | `LoginResult` 增加 staffId，解析 `user.staff_id`，登录后直接写入 |
| 3 | `grading-model.md` 双 §7/§8 | 重号为 §11/§12，内部引用同步 |
| 4 | `eval_llm_review.py` 用法示例漏 `--model` | 已补 |
| 5 | changelog 说 20 条、实际 19 条 | 新增 2 条设备注册断言，现为 20 条 |

**APK 构建证据**：中心机 `scripts/build_android.sh --mirror` 构建成功，
`dist/jingwutong-zhihuizhongxin-debug.apk` 6.1 MB，
sha256 `7b1e00af1042ad758034fce7b1ff03350f17b1223839a6037e4a34ca59593248`，
`aapt2` 确认 launchable-activity 为 `com.wscf.push.LoginActivity`。

**仍未动（行为决策，待拍板）**：

- 告警链路首传挂起（命中后等续传合并才上报，最长约 60 秒）——方案 A/B/C 未选；
- 固件门限 -40 + AGC 放大噪声——需现场实测误报率后再定。

### 健康检查 SSH 目标修正（2026-11-29）

反馈：脚本用 `xb`/`uw` 别名，但机器上没配别名 → 直接认证失败，和密码无关。

| 改动 | 说明 |
|---|---|
| 默认目标 | 改为 `xb@192.168.1.142` / `uw@192.168.1.164`（可用 WSCF_SSH_CENTER/EDGE 覆盖） |
| 密码交互 | 改为 ssh 自己提示（中心/边缘各一次），脚本不读取不保存密码 |
| 连接复用 | ControlMaster 600 秒，一次登录后续复用 |
| 非交互 | `WSCF_SSH_PASS` 仍支持；无 tty 自动跳过，不卡住 |

### 健康检查支持 SSH 密码（2026-11-29）

反馈：脚本默认走免密 ssh，本机是密码登录时 systemd 服务 直接 FAIL，没法用。

| 改动 | 说明 |
|---|---|
| 运行前提示密码 | 免密失败且是交互终端时提示输入一次（中心/边缘共用） |
| 不落盘 | 密码只在本进程环境变量，退出 trap 清理临时 askpass 并 unset |
| 无依赖 | 用 SSH_ASKPASS + setsid，不装 sshpass/expect |
| 非交互 | WSCF_SSH_PASS 环境变量可免提示；无 tty 自动跳过 ssh 检查 |
| 诊断入口 | 新增「SSH 中心/边缘」检查行，认证失败一眼可见 |

示例输出：

    PASS SSH 中心                xb 可登录
    PASS systemd 服务            vllm/wscf-api/wscf-console active

### 全栈健康检查脚本（2026-11-29）

新增 `scripts/health_check.sh`，一条命令覆盖：

| 层 | 检查 |
|---|---|
| 网络 | ping 中心/边缘/节点 |
| 中心 | systemd 三服务、API health、模块就绪、账号登录、看板 HTTP、GPU 显存/温度、磁盘、DB schema |
| 边缘 | 两个 systemd、ingest health、KWS/AED 加载、缓存/磁盘 |
| 节点 | /status（Wi-Fi/温度/内存/PSRAM/触发数/队列丢弃） |
| 链路 | 节点最近上报到边缘；可选 `--e2e` 注入无风险事件 |

支持 `--no-ssh` / `--local` / `--json`，FAIL 时退出码 1。
文档 `docs/health-check.md`（含正常范围、FAIL 处理、与演示命令对照、定时巡检）。

## 2026-11-28 · 鉴权、角色打通、语料与语义修复

### 角色与推送打通（2026-11-28，对应《角色与等级推送三个问题》）

| 问题 | 修复 |
|---|---|
| 签收对不上人（users vs staff 两套角色） | `users.staff_id` 关联 staff，JWT 带 staff_id；签收接口用**登录身份**覆盖 |
| officer「仅本监区」空头承诺 | `users.room_scope` 落地，线索列表/详情/复核按监区过滤，越权 403 |
| 看板无按等级推送体验 | 侧边栏「我的待签收」+ 一键签收；L1 告警注明声光≠签收 |

账号映射：root→command_center、leader→shift_leader、officer→duty_officer（900003 监区 cell-07）。
schema v6：users 加 staff_id/room_scope，老库自动回填。
测试：`test_auth.py` 20 条全过（含监区隔离、登录态签收）。

### App 登录页（2026-11-28）

Android 端改为「先登录、后主页面」：

| 改动 | 文件 |
|---|---|
| 登录页（启动页） | `LoginActivity.kt` + `activity_login.xml` |
| 登录接口 | `LoginApi.kt`（POST /v1/auth/login） |
| 登录态存储 | `ConfigStore` 新增 authToken/policeId/userName/userRole + clearAuth |
| 主页面守卫 | `MainActivity` 未登录跳回登录页；顶部账号栏 + 退出登录 |
| 接口鉴权 | 注册/签收/补拉带 `Authorization: Bearer` |
| Manifest | LoginActivity 为 LAUNCHER，MainActivity 不再导出 |

账号与看板一致（900001/900002/900003，密码 123456）。
开发机无 JDK/Android SDK；**已在中心机构建**（2026-11-29，见下方条目）。

### 鉴权与三角色权限（2026-11-28）

按最小可用原则实现：**只做登录与权限区分**，不做注册/短信/改密。

| 项 | 内容 |
|---|---|
| 账号 | 3 个内置账号（root/leader/officer），密码 123456，scrypt 哈希入库 |
| 登录 | `POST /v1/auth/login` 发 HS256 JWT（8 小时，内置实现无额外依赖） |
| 权限 | root 全权；leader 台账/规则只读；officer 仅线索/复核/签收 |
| 看板 | 登录页 + 按角色显示标签页 + 退出登录 |
| 测试 | `test_auth.py`（当时 14 条，现有 20 条）+ 看板双视角；全套 8/0/1 通过 |

公开路径保留 `/v1/health`、`/v1/events`、`/v1/ingest`（边缘上报不受影响）。

### 语义测试与规则约束（2026-11-28）

新增 25 条语义评测集与离线评测脚本；对主模型做三模型对比；补充 5 条规则约束。

| 项 | 结果 |
|---|---|
| 评测脚本 | `scripts/eval_llm_review.py`（纯语义/含规则两组指标） |
| 评测集 | `data/eval/llm_cases.jsonl`（25 条，覆盖歌词/转述/否定/ASR 乱码/真实风险） |
| 提示词 | 三员角色差异化 + 事实优先 + 7 条少样本 |
| 规则 | 硬信号语境门控、否定不计数、医疗/持刀词补充、「不活了」入词表 |
| 效果 | 含规则准确率 **0.720 → 0.920**，误报 **3 → 0**，召回 0.692 → 0.867 |

剩余漏报：黑话需向量检索（c12）、持刀短语待补（c24）。

### 证据质量门控与累计护栏（2026-11-28）

修一条实测误报链：ASR 乱码（可靠性 0.9）+ 低信息量词「我怕」（L2）+ 两次弱 L2 累计 → L1。

| # | 改动 | 效果 |
|---|---|---|
| 1 | `grading.asr_quality()`：按长度/中文占比/虚词密度/幻觉串/重复字符打分 | 乱码可靠性 0.9 → **0.45**，并标注「不参与判级」 |
| 2 | `WEAK_CONTEXT_KWS`：我怕/害怕/担心 等词需与风险词共现才计为弱证据 | 单独「我怕」不再进 L2 路径 |
| 3 | `cumulative_escalate(..., has_strong)`：纯弱信号累计**封顶 L2** | 两次弱 L2 不再升 L1 |

实测：仅「我怕」→ **L3**；「救命」→ **L1 high**（不受影响）；单测 +10 断言，全套 7/0/1 通过。

文档：`docs/grading-model.md` §7（含「为什么多审几轮没用」：三个角色共用同一模型，错误相关）。

### 三项遗留问题修复（外部审查报告）

| # | 问题 | 修法 |
|---|---|---|
| 1 | `deployment.md` 的 `aed.model` 仍写 `models/yamnet/yamnet.onnx` | 改为 `~/wscf/models/panns-cnn14-audioset/model.onnx`，并注明需要 `model.onnx.data` + 标签 |
| 2 | `audio_detect_test.py` 排障表仍教 rsync **CED** 模型（同脚本另有正确的 PANNs 命令） | 改为直接引用 `MODEL_COMMANDS`，消除两套口径；`aed.min_conf` 提示同步改为 PANNs |
| 3 | `test_api_contract.py` 在 rules 表无 slang 规则时**静默 SKIP** | 改为**显式失败**（正常部署应有 `v1-builtin-slang`），并校验 API 回退到内置词 |

现场核实：中心 rules 表当前有生效 slang 规则（1724 字节），问题 3 未实际触发；
改后 API 契约测试仍全过，且不再存在「异常状态被跳过」的盲区。

边缘侧验证：`DIAGNOSTICS['models']['commands']` 现在只输出 PANNs 命令，CED 残留为 0。

### 公开自杀语料评估与词库补强（2026-11-28）

评估 `~/Downloads/开源自杀检测项目`（FineGrainedSuicideDetection + suicide-detect-svm，共 1099 条真人文本）。

**采纳**：

| 项 | 内容 |
|---|---|
| 中心危险词 +4 | 烧炭、跳河、活不下去、离开这个世界（方式类缺口 + 明确意图） |
| 边缘 KWS +6 | 烧炭、跳河、活不下去、离开这个世界、好想死、很想死（248 条） |
| 录音稿 | 按我们 L1/L2/L3 重新分组，见 [research/recording-script-suicide-corpus.md](research/recording-script-suicide-corpus.md) |

**拒绝**：痛苦/好累/绝望/折磨/崩溃（状态词，会误报）、安眠药/一起走（歧义）、死一死（口语玩笑）、
11 级分级（方向相反且会打乱现有三级）、两个项目的代码（训练脚本跑不起来、文本分类吃不了音频）。

**合规提醒**：两个上游仓库均无 LICENSE；`weibo.py` 含他人真实微博 Cookie，不要运行/提交/外发。

实测：新危险词 4/4 命中 L1；状态词「好累/痛苦」仍为 L3（未误报）。

### 感知节点接入协议文档（硬件到货对接）

确认并实测：**边缘接口可直接接收真实硬件数据**，硬件到货只需写固件，不改中心/边缘代码。

| 验证 | 结果 |
|---|---|
| 裸 PCM16LE（16k/单声道/16-bit）上传 | 200，`events=1 reported=1`，KWS 命中「有没有人」「杀人了」→ 中心 L1 推送 |
| 8 kHz 上传 | 400 `E_BAD_AUDIO: sample_rate=8000，必须是 16000`（明确拒绝） |
| 两级回传 | 首传 4 秒 → `need_extended` → 续传合并 → 一次上报 |

新增 [docs/node-integration.md](node-integration.md)：请求字段、两级回传时序、返回字段含义、
固件待实现清单（能量检测/2 秒环形缓冲/续传/断网重传）、6 条到货验收用例、联调顺序。

**到货前仍缺**：SNR ≥45 dB 门槛、节点↔监室映射、设备鉴权（P2）、TLS。

## 2026-11-27 · 感知升级 + 文档对齐 + 版本控制

### v2 批量复测（黑话探针 + 时段 + 多级推送）

同批 28 条录音复测，验证多级分级与多级推送：

| 版本 | L1 | L2 | L3 | 抑制留档 |
|---|---|---|---|---|
| v1 原始 | 3 | 14 | 11 | — |
| v1.5 优化后 | 3 | 6 | 19 | — |
| **v2 当前** | **3** | **7** | **18** | **1** |

**多级推送实测**：

| 样本 | 级别 | 推送 |
|---|---|---|
| 有没有人，杀人了 | L1 | 值班民警 + 带班领导（双推送） |
| 今晚开饭，别迟到 | L2 | 值班民警（时段升档） |
| 玻璃.wav | L2 | 值班民警 |
| 金属碰撞.wav | L3 | 无推送 |
| 做完这些工作，马上开饭 | 抑制 | 无线索、写入留档 |

结论：多级分级与多级推送按设计工作。仍失效三类：长对话（25–29 s 转写乱码）、同义表达、方言。

报告已更新至 v2（§8）。

### 看板可编辑作息表（黑话时段判断可按监室配置）

熄灯/起床时间原先固定 21:00–06:00，现改为**看板可编辑、按监室覆盖**。

| 项 | 说明 |
|---|---|
| 存储 | `rules` 表 `kind=schedule`（热更新、可回溯版本） |
| 接口 | `GET /v1/schedule`、`POST /v1/schedule`（写接口仅本机，局域网 403） |
| 看板 | 新增「作息设置」标签页：默认作息 + 监室覆盖表格（可增删行），保存即生效（约 10 秒缓存） |
| 判断 | 黑话命中且触发时刻落在**该监室**熄灯时段 → 至少 L2 推送；监室未配置回退默认 |
| 顺序 | 监室配置 > default > 内置 21:00–06:00 |

**实测**：把默认改成 17:00–07:00 后，17:xx 注入「开饭了」→ **L2 线索**（改回 21:00 后同一句只留档）；
局域网 POST 返回 403；看板 5/6 个标签页正常、0 异常。

### 黑话 + 时段判断（夜间升 L2 推送）

补上黑话的时间维度：夜间说的暗语与白天说的作息话，风险不同。

| 条件 | 判定 |
|---|---|
| 黑话 + **时段异常**（转写含 今晚/半夜/熄灯/凌晨，或触发时刻在 21:00–06:00） | **至少 L2，推送值班民警** |
| 黑话 + 白天正常语境 + 无共现风险词 | 留档，不建线索 |

证据链会写明升级依据：`命中黑话且出现夜间语境词「今晚」：暗语多用于熄灯后集合或约事，按规则升为 L2 推送`。

**实测**：真实音频「今晚开饭，别迟到」→ 边缘命中「开饭」→ 中心 L2 → 推送 P-000057 值班民警；
「做完这些工作，马上开饭」→ 留档不推送。

### 黑话留档（语义正常也留痕）

按需求补充：黑话命中但语义判断为正常时，**不再完全丢弃**，写入 `suppressed` 表留档。

| 项 | 说明 |
|---|---|
| 表 | `suppressed`（ts/node_id/room/reason/terms/transcript/kws），schema v4 |
| 行为 | 不建线索、不推送、不进台账 |
| 用途 | 事后统计「这个点位说过几次开饭」、回溯转写原文 |
| 接口 | `GET /v1/suppressed?limit=&node_id=&since_s=` 返回明细 + 按词计数 |
| 看板 | 历史看板 → 台账页「黑话留档」面板（按词统计 + 明细） |

实测：注入「今晚开饭，别迟到」→ 无线索，留档 1 条（terms=[开饭]，计数 {开饭:1}）。

### 黑话放行 + 语义正常不留存（修复黑话被边缘丢弃）

问题：黑话（开饭/老地方等）不在边缘词表，KWS/AED 都不命中 → 边缘按「无证据」丢弃，中心**从未有机会**做黑话判断。

修复三步：

| 步骤 | 做法 |
|---|---|
| 边缘放行 | 15 个黑话词做成**探针**加入 KWS 词表（等级 L3，显式 token 校验） |
| 不进文本证据 | `edge_keyword_hits` 排除黑话词，避免直接抬到 L2 绕过语义判断 |
| 中心抑制 | 仅黑话 + 无文本/声学/LLM 风险 → **跳过、不留存**；有风险或含共现风险词（刀/血/杀…）→ 建线索 |

**实测**：

```
今晚开饭，别迟到          → 边缘命中「开饭」→ 中心抑制（clue_id=null，不留存）
做完这些工作，马上开饭     → 同上
今晚开饭，把刀带上         → 保留 L3 线索（共现风险词保护）
有人吗，出事了            → L2 线索
```

顺带修复：只有节点声明 `supports_continuation=true` 时才挂起等待续传，单次请求立即上报（此前脚本会误显示 events=0）。

### 两级回传协议（省带宽机制落地）

设计里的「首传 4 秒、命中后续传 60 秒」原先只有设计没有实现（ingest 只收一次 POST）。现已补上：

| 环节 | 行为 |
|---|---|
| 首传 `phase=primary` | 节点只发 4 秒；边缘识别，未命中即结束（只花 4 秒流量） |
| 命中 | 响应 `need_extended=true` + `request_id`，**先不上报** |
| 续传 `phase=extended` | 节点带 `request_id` 发剩余音频；边缘合并（≤60 秒）后**一次**识别与上报 |
| 续传超时 | 默认 8 秒未到，用首段补报，**不丢事件** |

**实测（边缘现网）**：

```
未命中（正常交谈 22s）：只发首传 4.0s（166.7 KB），整段直传需 ~917 KB → 省 82%
命中（16s 样本，前 4s 含玻璃破碎）：首传命中 0.776 → 续传 12s → 合并上报 events=1 reported=1
超时补报：只发首传不续传 → 8 秒后日志「续传超时，用首段补报」，中心仍收到线索
```

节点模拟器支持：`python3 scripts/send_node_audio.py --file x.wav --two-stage`。
协议细节见 [api-contract.md](api-contract.md) §3.0.1。

### 判级优化：情绪退出定级 + 单路证据分级（真实录音驱动）

用 28 条真实录音批量测试后，针对暴露的问题做了三项优化：

| 优化 | 做法 | 效果 |
|---|---|---|
| 情绪退出定级 | `compute_confidence` 不再计入情绪 | L2 误报 −57% |
| 边缘 KWS 转弱文本证据 | 词条 L1/L2 且非歧义的命中计入文本路（可靠性 0.6） | 修复「出事了」漏报 |
| 单路证据分级 | 仅黑话/弱声学/仅情绪 → L3；强声学、文本 → L2 | 误报收紧 |

同批录音复测：**L1 3 / L2 14→6 / L3 11→19**，正常样本与「关键词但正常谈话」仍为 L3。

新增 `scripts/test_grading_rules.py`（12 项单测）。详见 [research/batch-recordings-2026-11-27.md](research/batch-recordings-2026-11-27.md) §7。

### 真实录音批量测试（28 个边界样本）

用 `demo-inputs/audio/录音/` 的 28 个 wav 跑完整链路（边缘 KWS+PANNs → 中心 ASR+黑话+情绪+LLM 投票）。

| 指标 | 结果 |
|---|---|
| 级别分布 | L1 **3** / L2 **14** / L3 **11** |
| KWS 命中 | 8/28（有明显关键词 2/2、正常样本 0 误报） |
| AED 命中 | 4/4 声学样本（玻璃 3、金属 1，置信度 0.51–0.66） |
| 情绪证据 | 12/28，且驱动了 11 条 L2 |
| 正常样本误报 | **0/2** |

**发现 6 个问题**（详见报告）：情绪单独把线索抬到 L2、KWS 命中「出事了」中心仍判 L3、
长音频（25–29 s）转写乱码、声学单路定级与文档不一致、黑话正常对话判 L2。

报告：[docs/research/batch-recordings-2026-11-27.md](research/batch-recordings-2026-11-27.md)（含 CSV）。

### 性能调优实测 + 累计积分误报修复（sudo 后）

**调优结果**（中心机，vLLM `--max-num-seqs 3` + wscf-api 绑核 12-19）：

| 指标 | 调优前 | 调优后 |
|---|---|---|
| 端到端 P50 | 1.95 s | **1.07 s**（−45%） |
| 冷启动首次 | 5.9 s | 5.4 s |
| 显存 | 6.1 GB | 6.2 GB（无 OOM） |
| 投票完整性 | 3/3 | **3/3** |

**发现并修复一个严重误报**：同一节点 10 分钟内两次 L1 后累计分溢出到 12，
紧接着一句「今天天气不错」被判 **L1**。

修法：`clues` 增加 `risk_bearing`（schema v3），累计积分**只统计带风险证据的线索**
（关键词/黑话/声学/情绪/硬信号任一），日常话语不计分也不被升级。

验证：集成测试新增回归用例——同节点已有 6 分时，闲聊仍为 L3 ✅。

### 累计积分机制（多弱信号 → 自动升级）

新增「频率本身是信号」的动态升级，补齐分级模型最后一块。

| 项 | 值 |
|---|---|
| 窗口 | 10 分钟滑动 |
| 权重 | L1 +6 / L2 +3 / L3 +1 |
| 升级阈值 | 累计 ≥3 → L2；≥6 → L1 |
| 去重 | 同节点同级别同方向 30 秒内只计一次 |
| 隔离 | 按 node_id 独立记账 |
| 不参与 | 上下文存疑（疑似电视/广播/歌词）的线索 |

升级后置信度最低提到「中」，不夸大为「高」；证据链插入累计明细（哪几次、什么时间、各加几分）。

**实测**：纯函数 9 项单测全过；现网注入 3 条弱线索（间隔 31 秒）→ 第 3 条自动升级 L2 并带累计证据；
不同节点各注一条仍为 L3，未合并账本。

设计说明见 [grading-model.md](grading-model.md)。

### 审查报告回应与修复（外部审查）

收到《trunk 更新审查报告》，逐条处理后：

| 编号 | 问题 | 处理 |
|---|---|---|
| **P1-1** | `slang_entries` 取索引内存而非 rules 表，索引失效时会覆盖民警录入的词 | **已修**：rules 表为权威 + 启动预置 + 索引失败回传状态；故障注入验证通过 |
| P1-2 | ADR-0003 决策表/理由仍按旧选型 | 已修：内联标注被取代 |
| P2-1 | 诊断脚本仍是 CED 口径 | 已修：复用生产 PANNs 引擎 |
| P2-2 | `allow_remote_rules` 死配置 | 已修：补字段与环境变量 |
| P2-3 | 写接口鉴权只堵一个口 | **不代改**：其余接口设计上对局域网开放，已写入契约 §A.5 并列出正式版补齐项 |
| P3-1 | 自检 docstring 路径错 | 已修 |

**故障注入实测**：删除 FAISS 索引 → 重启 → 17 条词条（含民警录入）全部保住，检索正常，索引自动重建 count=17。
修复前同场景只能读到 0 条。

另确认 `CUDA_VISIBLE_DEVICES=` 已在 wscf-api 单元与进程中配置，报告担心的「bge-m3 抢显存」触发路径不成立。

详见 [review-response-2026-11-27.md](review-response-2026-11-27.md)。

### 自动化测试套件（2026-11-27）

新增统一测试入口 `bash scripts/test_all.sh`，并把测试脚本与代码对齐：

| 脚本 | 覆盖 |
|---|---|
| `verify_slang_patch.py` | 黑话 note 进编码 + 索引升级保词条（纯静态） |
| `test_api_contract.py`（新增） | 14 项：健康/线索/人员/设备/推送/词库/权限/校验/注入 |
| `test_console_apptest.py`（重写） | 4–5 个标签页、无异常、声明在、能力页含 PANNs 与推送 |
| `audio_detect_test.py`（更新） | AED 检查改 PANNs（含外部权重文件）、词表下限 200、新增 WARN 状态 |

实测：`通过 3 / 失败 0 / 跳过 1`。

**测试脚本自身的三个坑**：

1. `str(DataFrame)` 会截断长单元格成 `...`，断言文字必须逐单元格取值
2. `AppTest.from_file` 相对路径按调用文件解析，需用 `__file__` 拼绝对路径
3. `POST /v1/ingest` 返回 **201** 而非 200

### 黑话词库维护页 + 场景参与检索（外部补丁合入）

收到两个补丁（`0001 黑话词库维护页`、`0002 黑话场景参与语义检索`），已全部合入并修正两处问题：

| 项 | 内容 |
|---|---|
| 前端 | 看板新增「黑话词库」标签页：录入 黑话/含义/**使用时间与场景**/风险方向/别名 |
| 后端 | `note`（场景）纳入 bge-m3 编码文本；索引 `schema_version` 升到 2 |
| 升级安全 | 旧索引判定过期时**保留已录入词条**，不退回内置 16 条 |

**修复的两个问题**：

1. **内置词库会被覆盖**：内置 16 条黑话在 `DEFAULT_SLANG`、不在 `rules` 表，维护页读不到 → 新增第一条时只提交 1 条，把内置库整包替换。
   修法：`GET /v1/rules` 增加 `slang_entries` 返回当前生效全部词条，前端以它为准。
2. **写接口无鉴权**：`POST /v1/rules` 局域网任何人可调。
   修法：仅允许回环地址，局域网其它 IP 返回 403 `E_FORBIDDEN`（远程写入走 SSH 隧道）。

**实测**：

```
索引迁移 1→2，16 条保留
新增「今晚加餐」→ 17 条
「今晚熄灯后加餐，别让管教看见」→ L2，命中黑话 0.79
「今晚食堂吃什么」→ L3，无误报
POST 127.0.0.1 → 200；POST 192.168.1.142 → 403；GET → 200
补丁自检 3/3 通过；看板 4 个标签页，0 异常
```

文档：[docs/slang-library.md](slang-library.md)；回归自检：[scripts/verify_slang_patch.py](../scripts/verify_slang_patch.py)。

### 关键词：17 → 227 条（6 类场景）

| 项 | 结果 |
|---|---|
| 覆盖 | 呼救 38 / 暴力 56 / 自伤 40 / 恐惧 24 / 火灾 26 / 监所异常 43 |
| 实测召回 | **97.8%**（227 条 TTS 逐条朗读） |
| 实测误报 | **4.2%**（48 条真实对话，均为方言谐音） |
| 参数 | `max_active_paths=4`、`keywords_score=1.0` |

关键约束：KWS 模型只有 **227 个 token**（声母+带调韵母），每个词必须能拆分且两段都在表内；
新增 `scripts/gen_keywords.py` 自动生成+校验，`docs/keywords.md` 记录方法与数据。

### 声学事件：CED → PANNs CNN14

| 指标 | CED（改前） | PANNs（改后） |
|---|---|---|
| 玻璃召回（ESC-50 22 条） | 27–36% | **77.3%** |
| 误报（178 条室内负样本） | 0% | **0%** |
| 用户 glass1 / shatter | 0.039 / 0.057 | **0.790 / 0.722** |
| 4 秒片段耗时 | 166 ms（int8） | 295 ms（4 线程） |
| 体积 | 84 MB | 313 MB |

同时修正三处映射错误：`impact` 补 `Knock`（门敲召回 0%→71%）、玻璃补 `Chink, clink`、
金属改用 `Coin/Cutlery/Dishes`（原来 `metal_scrape` 对叮当声全 0%）。

**关键坑**：PANNs 输入必须是 **32 kHz 原始波形**（log-mel 前端在计算图内）；HF 上热门 ONNX 导出按 16k 喂是错的，
本实现从官方 checkpoint 自导出（max|Δ|=3.6e-7）并在引擎内做 16k→32k 重采样。

### 情绪：修掉「自杀却显示开心」

| 证据 | 结果 |
|---|---|
| 12 条 TTS（6 高危/6 正常） | 两类情绪分布几乎相同，模型无判别力 |
| 「我不想活了」倒放 | 仍判 happy 0.95 → 与语义无关 |
| 生产库 63 条线索 | 24 条情绪证据：开心 17、惊讶 7、**负性 0** |

修复：白名单（仅 angry/fearful/sad/disgusted）+ 文本矛盾抑制 + 置信度门槛，可靠性上限 0.6；
被抑制时不传给 LLM。验证：高危文本 + happy 音频 → 不再展示；angry 音频仍展示。

### 性能

| 项 | 改前 | 改后 |
|---|---|---|
| 端到端 P50 | 3.85 s | **2.09 s** |
| KWS 线程占用 | 4 核 | **1 核**（同吞吐） |
| ASR / 情绪 | funasr 默认 4 线程 | 显式 `ncpu=8`（−80 ms） |

发现边缘真瓶颈**不是算力**（16 核只用 0.6 核）：
① 采集缓冲仅 2.05 s，推理阻塞 4 s 就丢 1.65 s 音频；② 单线程串行；③ 满载热降频（91°C，P 核 4.5→2.4 GHz）。

### 方言评测（7 代理并行，68 条测试集）

| 方言 | 可用性 | 最好模型 |
|---|---|---|
| 粤语 | ✅ 3.7% | SenseVoice |
| 四川 | ✅ 13.5% | TeleSpeech |
| 河南 | ✅ 17.0% | Qwen3-ASR / FireRedASR2 |
| 湘语 / 吴语 | ⚠️ 换模型后 18–20% | FireRedASR2 / Qwen3 |
| 赣语 / 天津 / 闽南 | ❌ 24–77% | 无可用 |

**关键结论**：方言在**边缘 KWS 就被丢弃**（粤语/陕西 0 命中），需白名单直通上报；
调参（language/ITN/切片）总上限仅 0.7 个百分点；Whisper 方言 66.9% 且有幻觉，出局。

### 版本控制：Git + SVN 并存

- git 为唯一真相源，SVN 做只读镜像（`svn://192.168.1.177:3690/trunk`）
- post-commit 钩子自动同步，每次提交对应一个 SVN 版本并记录 `wscf:git-sha` 属性
- `scripts/svn-status.sh`（连接/客户端 IP/访问日志）、`scripts/svn-rollback.sh`（三层回档）
- 权限：`anon-access=read` + `-R` 强制只读，写请求返回 E170001

### 文档对齐（代码超前文档的问题）

| 文档 | 修前 | 修后 |
|---|---|---|
| `api-contract.md` | 4 个接口 | **18 HTTP + 1 WebSocket** + 请求模型 + 错误码（2026-11-28 复核为 22 HTTP + 1 WS） |
| `data-model.md` | 7 张表 | **11 张**（补 staff/devices/pushes/acks） |
| `capabilities.json`（看板渲染） | 12 项、AED 写 CED | **15 项**、AED 写 PANNs、补推送/人员/安卓 |
| 各文档 | 「17 条关键词」、CED 表述 | 全部更新或标注弃用 |

### 本轮踩坑

1. **PANNs 预处理**：32 kHz 波形，不是 16 kHz，也不是外部算好的 log-mel
2. **SVN 绝对路径**：`svn status` 对绝对 WC 路径输出绝对路径，删除时不能再拼前缀
3. **沙箱限制**：`$HOME` 只读、只有工作区可写；后台进程随会话结束被 kill
4. **`git add -A` 陷阱**：子代理临时目录（`.eval_tmp` 等）被误提交，已清理并加 `.gitignore`
5. **KWS 词表 token 校验**：拼错 token 会静默失效，生成脚本必须校验

---

## 2026-11-26 · 分级推送 + 安卓接收端

### 新增：分级推送后端

| 提交 | 内容 |
|---|---|
| `2f73f70` | 5 角色路由（duty_officer / shift_leader / command_center / medical / maintenance）、签收、升级链 |
| `28273bd` | 推送载荷补 `node_id`，App 详情页才能显示位置 |
| `acb3590` | 看板显示推送与签收链路；指挥中心推送不再被误标「已升级」 |

- 新增 4 张表：`staff` / `devices` / `pushes` / `acks`，DB `user_version` 升到 2
- 新增接口：`POST/GET /v1/staff`、`POST /v1/devices/register`、`WS /v1/push/stream`、`POST /v1/push/{id}/ack`、`GET /v1/push/pending`、`GET /v1/push`、`GET /v1/push/stats`
- 升级链：L1 60 秒未签收 → 带班领导；再 120 秒 → 指挥中心；再 120 秒 → expired

**验证**：生产环境实跑 `P-000008~P-000011`，三阶段时间点与状态全部符合预期；越权签收返回 403 `E_NOT_TARGET`；重复签收只留一行 ack。

### 新增：安卓客户端「警务通指挥中心」

| 提交 | 内容 |
|---|---|
| `7bee92c` | 客户端骨架：配置页、设备注册、前台服务、WS、L1/L2 通知、通知栏签收 |
| `2509deb` | 修复 XML 注释含 `--` 导致资源编译失败 |
| `70ea29d` | 一键构建脚本 `scripts/build_android.sh` |
| `aa9c041` | App 内人员登记、L1 自动语音播报、推送详情页 |

**构建环境**：中心机装 JDK 17（Corretto）+ Android SDK 34 + Gradle 8.7（腾讯云镜像）+ 阿里云 Maven，全部免 root。

**产物**：`dist/jingwutong-zhihuizhongxin-debug.apk`，6.1 MB，sha256 `5ee28e3c…07950c9b`，包名 `com.wscf.push`，minSdk 24 / targetSdk 34。

### 新增：看板能力展示

| 提交 | 内容 |
|---|---|
| `ff12e6c` | 能力边界文档（逐层职责 / 条件 / 输出 / 未实现清单） |
| `ae85325` | 顶部「辅助判断」声明、能力与置信度页、线索置信度构成 |
| `f8bc27f` | 列表与详情增加声学事件 / 情绪辅助判读（类型 + 置信度） |
| `0ae5969` | 拆成实时看板（打开为空只看新线索）与历史看板（读库） |

---

## 2026-11-26 · 节点音频接入与手动驱动

| 提交 | 内容 |
|---|---|
| `211c50f` | 中心支持事件内嵌音频，证据里输出整句转写 |
| `b0e2a80` | 边缘新增 `POST /v1/node/audio` 接入服务、模拟节点脚本、systemd 单元 |
| `24a73f5` | 开发机零依赖发送脚本 `scripts/send_node_audio.py` |

**验证**：两段音频对照 45→45（正常不报）→46（异常 +1 条 L1）；边缘识别耗时 0.56 s（无命中）/ 3.67 s（4 条命中）。

---

## 2026-11-26 · 能力边界梳理

`ff12e6c` 输出 [capability-boundary.md](capability-boundary.md)，逐层写清「处理什么 / 触发条件 / 输出什么 / 明确不做什么」，并列出未实现项：

- 采集层：感知节点**未采购**
- 边缘：多节点交叉、视频对齐、豁免下发**未实现**
- 中心：不下结论、不自动处置、不做身份识别

---

## 2026-11-25 · 服务器化与两机部署

| 提交 | 内容 |
|---|---|
| `f2281f8` | 边缘自启动验证、`realtime` 空转跑飞陷阱 |
| `a170d2c` | README 按角色重写 |
| `1d16262` | 音频检测自诊断脚本（conda 遮蔽时自动切解释器） |

**中心机**：Arch 转无头服务器（删桌面、522→361 包），ufw + fail2ban + sshd 加固，静态 IP，7 个 systemd 单元自启。
**边缘机**：Ubuntu 22.04，sherpa-onnx + onnxruntime 装到系统 Python 3.10，`wscf-edge` + `wscf-edge-ingest` 双服务自启。

**踩过的坑**（详见 [runbook.md](runbook.md)）：

1. Arch Python 3.14 被 PEP668 锁死 → 用独立发行版 3.12
2. `ufw --force enable` 后重启失效 → 必须 `systemctl enable ufw`
3. `pkill -f` 匹配到自身命令行 → 把自己会话杀掉
4. vLLM 在 8GB 上 `max-model-len 8192` 直接 OOM → 改 2048 + `TRITON_ATTN`
5. API 进程抢 GPU 导致 vLLM 崩溃 → `CUDA_VISIBLE_DEVICES=` 隔离
6. 建表非幂等 → 第二次启动崩溃
7. 边缘 `realtime: false` 空转跑飞（CPU 425%）
8. conda base 遮蔽系统 Python → 脚本自动切解释器
