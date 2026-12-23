# 中心服务代码结构

状态：草稿 | 更新：2026-12-08 | 契约版本：api-contract.md 1.0 / data-model.md 1.0；判级 v3 以 `grading.mode=context` 运行，见 [grading-model.md](grading-model.md)；portal 8501/8502 已含 SSE/监室树/解释面板/黑话 CRUD。

本文件说明中心服务骨架的目录、模块职责、三节点研判图的数据流，以及本地/远程两种运行方式。接口字段与数据表结构分别以 [api-contract.md](api-contract.md) 与 [data-model.md](data-model.md) 为唯一权威。

## 1. 目录结构

```text
WSCF/
├── app/
│   ├── __init__.py           # 包标识与版本号
│   ├── config.py             # config.yaml + 环境变量 -> 强类型配置
│   ├── db.py                 # 数据库读写：sqlite/postgres 双后端 + open_database 工厂（生产 PG）
│   ├── grading.py            # 硬信号、置信度、L1/L2/L3 判级规则
│   ├── pipeline.py           # 判级 v3 快慢路径 + 证据组装 + 落库；回滚路径为 LangGraph 三节点 + 三员投票
│   ├── main.py               # FastAPI：REST / SSE / 错误码
│   ├── console.py            # Streamlit 值班看板（已停用，保留回滚）
│   ├── grading_context.py    # v3 慢路径：上下文窗口 + 语义结论 + 证据分/封顶 + 决策表
│   ├── slang_matcher.py      # 黑话语料 JSON + 季节/节日/时段/监室/同现条件匹配（ASR 变体归一）
│   ├── portal/               # 前后端分离 portal（8501 后台 / 8502 大屏）
│   │   ├── main.py           # create_app：/api 路由 + SPA 托管（WSCF_PORTAL_MODE=admin|screen）
│   │   ├── api/screen.py     # /api/screen/state（area/cell 过滤、ETag）、/api/screen/stream（SSE 代理）、/read
│   │   ├── api/tree.py       # /api/cells CRUD + /api/tree（监区→监室→犯人）
│   │   ├── api/clues.py      # /api/clues 列表（status/level/room/area/cell/inmate/only_new）、详情、复核、音频代理
│   │   ├── api/clues_related.py # /api/clues/{id}/related：解释因子/相关消息/上下文/音频
│   │   ├── api/rules.py      # /api/rules/slang：读 + CRUD（写仅 root；原子写+备份+审计）
│   │   ├── api/emotion_live.py # /api/emotion/live/*：实时偏离试验（/live 页）
│   │   ├── api/ 其余          # health/auth/models/staff/areas/inmates/devices/common
│   │   └── sql/schema.sql    # portal 表结构（含 public.cell、inmate.cell_id）
│   └── adapters/
│       ├── __init__.py       # 模型目录就绪探测
│       ├── llm.py            # vLLM OpenAI 兼容客户端（串行、JSON 约束）
│       ├── asr.py            # SenseVoice-Small（CPU，FunASR）
│       ├── emotion.py        # emotion2vec+ base（CPU，FunASR）
│       └── vector.py         # bge-m3 + FAISS 黑话检索（CPU）
├── scripts/
│   ├── smoke.py              # 四模型自检，逐个打印 PASS/FAIL
│   └── ingest_demo.py        # 样例集注入并对照 expected_level
├── config.yaml.example       # 全部配置键与默认值（含 grading.mode / grading.slang_path）
├── config/slang_terms.json   # 黑话语料（季节/时段/同现条件；当前 4 条样例）
└── requirements.txt          # 与远程 .venv 一致的固定版本
```

## 2. 模块职责

| 模块 | 职责 | 不负责 |
|---|---|---|
| `app/config.py` | 读 `config.yaml`、`WSCF_*` 环境变量，解析 `~`/相对路径（相对启动工作目录，可用 `WSCF_BASE_DIR` 覆盖），创建数据目录 | 业务规则 |
| `app/db.py` | sqlite/postgres 双后端（方言转换、行兼容、事务）；`open_database` 工厂；事件幂等写入；线索/证据/投票/台账/规则/审计读写；`is_conclusion` 恒定写 0 | 判级 |
| `app/grading.py` | 硬信号检测、场景佐证、置信度三档、L1/L2/L3 映射、建议措辞、主席汇总；v3 决策表/证据分在 grading_context.py | 调用 LLM |
| `app/pipeline.py` | 准备阶段（音频 -> ASR）、v3 快慢路径（context 模式 `_run_context`/`_finalize`与 7B/4B 委员会）、回滚路径 LangGraph 三节点 + 三员投票、证据链与线索落库 | HTTP 协议 |
| `app/main.py` | 路由、请求校验、错误码、SSE 广播、限流、健康检查；把事件归一化为契约 §3.1 | 模型推理 |
| `app/console.py` | 旧 Streamlit 值班看板（已停用）；功能由 portal 8501/8502 承接 | 直接读写数据库（统一走 REST） |
| `app/grading_context.py` | v3 慢路径纯函数：前后文窗口、语义结论归一、证据分/封顶、决策表、LLM prompt 构造 | 调用模型 / 落库 |
| `app/slang_matcher.py` | 读 `config/slang_terms.json`：月份/节日/时段/监室/同现与排除条件、ASR 变体归一；命中只作证据 | 直接定级 |
| `app/portal/api/screen.py` | 大屏快照（area_id/cell_id/inmate_id 过滤、ETag/304）、SSE 变更通知（代理中心 `/v1/stream`，事件统一 `screen.changed`）、已读回执 | 判级 |
| `app/portal/api/tree.py` | 监室 CRUD + 监区→监室→犯人树（`GET /api/tree`）；软删、同名校验、`E_CELL_NOT_EMPTY` | 判级 |
| `app/portal/api/clues.py` | 大屏线索接口：列表（status/level/room/area/cell/inmate/only_new）、详情、复核（screen 免登录 / admin JWT）、音频代理 + audit_log | 判级 |
| `app/portal/api/clues_related.py` | `GET /api/clues/{id}/related`：解释因子、触发/证据消息、context_refs、音频 URL；解析 7B/4B/原文引用 | 判级 |
| `app/portal/api/rules.py` | `GET /api/rules/slang` 读语料 + `POST/PUT/DELETE` CRUD（仅 root；原子写+备份+审计） | 直接改判级规则 |
| `app/adapters/llm.py` | 调 `http://127.0.0.1:8000/v1`；进程级串行锁、2048 上下文预算、JSON 提取容错 | 业务判断 |
| `app/adapters/asr.py` | 仅当事件缺 `text` 时兜底转写（SenseVoice-Small，CPU）；正常链路用 .156 边缘转写 | 语义理解 |
| `app/adapters/emotion.py` | 旧 emotion2vec 适配器，默认停用（`WSCF_EMOTION_MODE=legacy` 才用）；情绪默认用 .156 边缘基线偏离 | 分级 |
| `app/adapters/vector.py` | bge-m3 编码 + FAISS 内积索引；黑话原词命中优先，未命中才用高相似度兜底 | 判定风险等级 |
| `scripts/smoke.py` | 依次检查 LLM 可达、ASR、情绪、向量；默认真实加载模型，`--quick` 只查目录 | 启动服务 |
| `scripts/ingest_demo.py` | 读 `demo-inputs/samples/samples.json`，逐条 `POST /v1/ingest`，打印实际级别与 `expected_level` 对照 | 生成音频 |

所有模型适配器都是**懒加载**：进程启动不占内存，第一次真正用到时才加载；健康检查只做目录/接口探测。

> 判级 v3（快慢路径、上下文判级、黑话语料、时间/季节语境）已实现（2026-12-06）：`grading.mode=per_utterance` 为默认旧逻辑，`context` 启用快慢路径上下文判级，回滚只需改回 `per_utterance` 并重启 wscf-api；规则与验收见 [grading-model.md](grading-model.md) §10.5。`app/grading_context.py`、`app/slang_matcher.py`、`config/slang_terms.json`（4 条样例）均已落地。

> 数据库与 portal 相关：`app/db.py` 支持 sqlite/postgres 双后端（`open_database` 工厂）；portal 登录读 PG `core.users`（`WSCF_PORTAL_ACCOUNT_SOURCE=auto`）；`app/portal/ingest.py` 支持 postgres 源（`WSCF_INGEST_SOURCE=postgres`），读 `core` 写 `public`。
>
> 判级 v3 线索新字段（`core.clues`）：`context_refs`(JSONB) / `audio_ref` / `grade_status` / `session_id`；历史线索 `grade_status` 为空（旧规则），大屏「仅新线索」即按此过滤。portal api 现有 `screen`（大屏快照/SSE/已读）、`tree`（监室 CRUD + 监室树）、`clues`（大屏线索/复核/音频代理）、`clues_related`（解释面板数据）、`rules`（黑话 CRUD）。

数据库初始化是幂等的：`app/db.py` 保留 data-model.md 的 DDL 原文，执行时转换为 `CREATE TABLE/INDEX IF NOT EXISTS`，逐条语句放在显式事务中，并用 `PRAGMA user_version` 做 schema 版本守卫；重复启动不会报 `table already exists`。版本高于当前程序时拒绝启动并提示备份/重建。

## 3. 三节点图的数据流

```text
事件 JSON（契约 §3.1）或演示注入载荷
        │
        ▼
main._build_ingest_event / EventIn 校验
   ├─ 文本载荷：type=keyword，trigger=文本前 40 字
   ├─ 音频载荷：base64 落盘 media.root/{box}/{yyyymmdd}/{hhmmss}_{seq}.wav
   └─ 契约事件：原样归一化
        │
        ▼
events 表（event_id 幂等；重复事件直接返回既有 clue_id）
        │
        ▼
pipeline._prepare（图外，同步）
   ├─ 有音频且无显式文本 -> SenseVoice ASR 转写
   ├─ 文本为空时回退 event.trigger
   ├─ grading.detect_hard_signal：显式危险词
   └─ grading.scene_support：高危房间、夜间
        │
        ▼
LangGraph（`per_utterance` 回滚路径）：START ──> slang_check ──┐
                 └─> emotion_infer ─┴──> vote_grade ──> END

> 现网 `grading.mode=context`（判级 v3）不走上面的三节点图：快路径只落转写/情绪/声学 + 硬信号，慢路径由 `_run_context` 调用 7B/4B 双模型委员会 + `grading_context` 打分封顶；见本节末 v3 说明与 [grading-model.md](grading-model.md)。

slang_check（与 emotion_infer 并行）
   ├─ bge-m3 + FAISS 检索黑话：原词命中即采信；未命中原词时要求相似度 >= 0.82
   ├─ 显式危险词扫描（同时用于硬信号证据）
   └─ 文本情绪线索词（害怕/凭什么/忍你很久……，只作单路佐证）

emotion_infer（与 slang_check 并行）
   ├─ 有切片时调 emotion2vec+ base，9 类情绪 + 分数
   └─ 读取事件自带 aed[]（尖叫/撞击/玻璃/金属摩擦）

vote_grade（汇合两个节点）
   ├─ 三员 LLM 投票（回滚路径）：A 语义侧、B 感知侧、C 交叉盲审
   ├─ 每票输出 decision / conf / reason / risk_dir / context_type
   ├─ 规则判级：硬信号直通 L1；其余按置信度三档映射
   ├─ 组装 evidence[]、suggested_action、chair_summary
   └─ 写 clues / evidence / votes / ledger（L3 不写台账）
        │
        ▼
SSE：clue.created（全部）；alarm.triggered（仅 L1）；clue.updated（复核回写）
```

状态键（`PipelineState`）：`event / transcript / audio_path / hard_signal / scene / slang_matches / keyword_hits / emotion_cues / emotion / acoustic_events / errors / votes / vote_rows / evidence / level / confidence / risk_dir / suggested_action / chair_summary / model_tag / clue`。两个并行节点只写互不重叠的键；`errors` 使用 `operator.add` reducer 累加，避免并行写冲突。

> v3 快慢路径（2026-12-06 已实现）：`grading.mode=context` 时 `pipeline._prepare` 只落转写/情绪/声学标签（快路径不判级），候选事件进入 `_run_context`：取该会话前 2 后 2 句 / 60s 窗口 → `grading_context` 证据分/封顶/决策表 → `_finalize` 落线索并写 `context_refs`/`grade_status`/`audio_ref`/`session_id`。默认 `per_utterance` 仍为旧逐句判级。

上下文与并发约束：LLM 服务 `--max-model-len 2048 --max-num-seqs 1`。`LLMClient` 先用 `context_limit - max_tokens` 估算提示词字符预算，超出时保留 system 与最后一条 user 消息并做首尾截断；进程级锁 + 客户端锁保证同一时刻只有一个请求。因此业务服务必须用**单 worker** 启动。

## 4. 判级规则（以下为 `per_utterance` 回滚路径；现网 v3 规则见 [grading-model.md](grading-model.md)）

### 4.1 硬信号直通 L1（不经过 LLM）

| rule_id | 触发 | 结果 |
|---|---|---|
| `explicit_danger` | 文本/trigger/kws 命中显式自杀、自伤、伤人、求救短语 | L1，按类别给 risk_dir |

危险词只收录明确指向的短语（不想活、想死、一了百了、弄死你、同归于尽、救命、出人命……），不做单字“死”匹配，避免歌词与新闻误触发。

### 4.2 置信度与级别

| 置信度 | 条件（architecture §6.1） | 级别 |
|---|---|---|
| high | 文本路与声学路均命中 + 场景佐证 + 无未消解反对票 | L1 |
| medium | 单路命中、上下文不冲突、无未消解反对票 | L2 |
| low | 无命中，或上下文存疑（歌词/广播/新闻），或存在未消解反对票 | L3 |

护栏：

1. 只有硬信号，或“文本路与声学路同时命中”才能到 L1；LLM 单独支持最多到 L2。
2. 黑话原词命中是确定的“需人工复核”规则：即使模型反对，也按规则进入 L2，置信度按 medium 记录。
3. 三员全部反对且无人主张风险时，不视为“未消解反对”；只有“有人支持、有人反对”才记 objections。
4. L3 只入库统计，不写台账；线索列表仍可查询，看板按级别筛选。
5. 所有输出路径强制 `is_conclusion=false`，`db.create_clue` 固定写 0，读出时转 False。
6. `suggested_action` 只用“建议……尚需人工确认”措辞，不出现结论性或处置指令。

## 5. 接口实现

| 方法 | 路径 | 实现要点 |
|---|---|---|
| POST | `/v1/events` | Pydantic 严格校验契约 §3.1；节点白名单；event_id 幂等；返回 `{accepted, clue_id}` |
| POST | `/v1/ingest` | 同时接受演示注入载荷（`type=text/audio/event`，与 `demo-inputs/inject/inject.py` 兼容）和契约事件；返回线索摘要（含 level） |
| POST | `/v1/analyze` | 用线索原始事件重跑；LLM 不可达返回 E_MODEL_NOT_READY；生成新线索并记 ledger `escalated` |
| GET | `/v1/clues` | 支持 `level/status/from/to/limit/offset`，返回 `{items,count,total}` |
| GET | `/v1/clues/{clue_id}` | 返回契约 §5 结构，含 evidence[] 与 votes{}；不存在返回 E_CLUE_NOT_FOUND；v3 线索含 `context_refs`/`audio_ref`/`grade_status`/`session_id` |
| GET | `/v1/clips/<clip_ref>`（边缘） | `edge/ingest_server.py`：解密 7 天缓存返回 `audio/wav`；`X-Edge-Token` 校验 `WSCF_EDGE_CLIP_TOKEN`（未配置退回 `ingest.allow_cidrs`）；404 不存在/非法、410 过期、403 鉴权失败 |
| POST | `/v1/clues/{clue_id}/review` | 回写 `review_result/reviewed_by/reviewed_at/status`，写 ledger `reviewed` 与 audit，SSE 推 `clue.updated` |
| GET | `/v1/evidence/{clip_ref}` | `media.root` 下安全解析，禁止目录穿越；缺失返回 E_CLIP_NOT_FOUND |
| GET | `/v1/ledger` | 台账分页与按级别/时间过滤 |
| GET/POST | `/v1/rules` | 读取/下发规则；`kind=slang` 激活时热重建 FAISS 索引 |
| GET | `/v1/health` | `llm/asr/emotion/vector/edge/db/ready`，5 秒缓存 |
| GET | `/v1/stream` | SSE：`clue.created`、`clue.updated`、`alarm.triggered`（仅 L1）、`system.status`，15 秒心跳 |

错误码完全使用 api-contract §6：`E_INVALID_PAYLOAD`(400)、`E_UNKNOWN_NODE`(400)、`E_CLIP_NOT_FOUND`(404)、`E_CLUE_NOT_FOUND`(404)、`E_MODEL_NOT_READY`(503)、`E_RATE_LIMITED`(429)、`E_INTERNAL`(500)。

### 5.1 Portal 接口（8501 后台 / 8502 大屏）

| 方法 | 路径 | 实现要点 |
|---|---|---|
| GET | `/api/clues` | `status=pending\|reviewed\|closed\|all`、`level`、`room`、`area_id`、`cell_id`、`inmate_id`、`only_new=1`、`limit`；`only_new` 只返回 `grade_status` 非空的新规则线索 |
| GET | `/api/clues/{id}` | 线索详情：等级/风险方向/依据/上下文/证据/音频可用性/复核状态 |
| GET | `/api/clues/{id}/related` | 解释面板数据：factors（含 7B/4B/原文引用）/触发与证据消息/context_refs/audio_url；免登录 |
| POST | `/api/clues/{id}/review` | 写回复核状态与 `audit_log`；screen 模式免登录 actor=screen，admin 模式需 JWT |
| GET | `/api/clues/{id}/audio` | 代理边缘 `GET /v1/clips/<clip_ref>`（`audio_ref` 优先，`event_ids[0]→core.events.clip_ref` 兜底）；写 `audit_log(action=audio.play)`；404/410/502 映射 |
| GET | `/api/screen/state` | 顶层 `clues`（待复核 30 条）；`messages[]` 含 `clue_id`/`acoustic_tags`；支持 `area_id/cell_id/inmate_id` 范围过滤；ETag/304 |
| GET | `/api/screen/stream` | SSE 变更通知：httpx 异步流式代理中心 `/v1/stream`，上游事件统一改写为 `screen.changed`；Last-Event-ID 透传；超时/断线优雅结束 |
| POST | `/api/screen/read` | 大屏点击犯人后把该犯人未读消息置已读：`{"inmate_id"}` → `{"ok","updated"}` |
| GET | `/api/tree` | 监区→监室→犯人三级树（只含未删除；未分配监室的不进树）；免登录 |
| GET/POST/PUT/DELETE | `/api/cells` | 监室 CRUD：读免登录，写 root/leader；软删；同监区名称唯一；有犯人 409 `E_CELL_NOT_EMPTY` |
| GET/POST/PUT/DELETE | `/api/inmates` | 列表支持 `q/area_id/cell_id`；item 含 `cell_id/cell_name`；写接口接受 `cell_id`（area 由监室推导，PUT 未传保留原监室） |
| GET | `/api/devices/{id}/baseline-info` | 基线四维 + 绑定犯人；无基线 200 + `baseline:null` |
| POST | `/api/devices/{id}/record-baseline` | 板子录制并建基线（`WSCF_RECORD_API`，缺省回退 `WSCF_EDGE_API`） |
| GET | `/api/rules/slang` | 读 `config/slang_terms.json`（需登录） |
| POST/PUT/DELETE | `/api/rules/slang[/{id}]` | 黑话 CRUD（读需登录，写仅 root；原子写 + 写前备份 + `audit_log(action=rules.slang.*)`） |
| GET/POST/PUT/DELETE | `/api/staff`、`/api/areas`、`/api/inmates`、`/api/devices` | 管理端 CRUD/绑定/软删（写仅 root/leader；脱敏与 409 错误码见 portal-api.md §11） |
| GET | `/api/health` | 服务与依赖健康（公开） |
| POST | `/api/auth/login` | 登录签 JWT（公开） |
| GET | `/api/auth/me` | 当前账号（需登录） |
| GET | `/api/models/status` | 模型上线状态（需登录，支持 `force=1`） |
| GET/POST/DELETE | `/api/emotion/live/*` | 实时偏离试验（8501 `/live` 页；会话内存 + 共享基线文件，见 emotion-baseline-integration.md） |

> 上表是 8501/8502 主链路；完整路由、参数与错误码以 [portal-api.md](portal-api.md) 为准。

### 5.2 Portal 表结构（2026-12-07 v4：监室）

Schema 文件：`app/portal/sql/schema.sql`（启动时幂等补列/回填，迁移脚本 `migrate_v2.sql` / `migrate_v3.sql`）。

`public.cell`：

| 字段 | 类型 | 说明 |
|---|---|---|
| `cell_id` | TEXT PK | 主键（CRUD 生成 `C-001` 序号；启动回填生成 `C-M<8 位哈希>`） |
| `area_id` | TEXT | 所属监区（`prison_area.area_id`） |
| `name` | TEXT | 监室名；同监区内未删除监室名唯一 |
| `capacity` | INT | 容量，可空 |
| `status` | TEXT | 默认 `normal` |
| `deleted_at` | BIGINT | 软删时间戳（NULL=未删除） |
| `created_at` | BIGINT | 创建时间戳 |

`public.inmate` 新增：

| 字段 | 类型 | 说明 |
|---|---|---|
| `cell_id` | TEXT | 所属监室；启动时按 `inmate.area_id + room` 幂等回填；未分配可为 NULL |
| `room` | TEXT | 保留兼容旧数据/旧前端 |

关系：`prison_area 1─N cell 1─N inmate 1─1 device`（部分唯一索引强制 1:1）；`inmate.area_id` 仍保留，通过监室分配时后端按 `cell_id` 反推监区。

## 6. 如何跑起来

### 6.1 判断机 xb .142（完整链路，推荐）

前提：vLLM 已由 systemd 常驻（`127.0.0.1:8000`），模型位于 `~/wscf/models/`；PG/portal 在 .156。

```bash
cd ~/wscf
cp config.yaml.example config.yaml          # 按现场改 llm/model_dir/db/media
~/wscf/.venv/bin/python scripts/smoke.py --config config.yaml   # 四个 PASS 再继续
~/wscf/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8080 --workers 1
# 看板/大屏由 .156 的 portal 提供：8501 后台 / 8502 大屏
# 演示注入并对照 24 条样例预期
~/wscf/.venv/bin/python scripts/ingest_demo.py --url http://127.0.0.1:8080
```

注意 `--workers 1` 不能省：LLM 串行锁、数据库写锁和 SSE 总线都是进程内的。

### 6.2 本地开发（依赖远程服务）

本机只有 Python 3.14 且没有 GPU/模型依赖，**只能做语法检查**：

```bash
python3 -m py_compile app/*.py app/adapters/*.py scripts/*.py
```

若要在本机跑 FastAPI，而推理仍在判断机 xb(.142)：

```bash
# 1) 建隧道，把 xb 的 vLLM 与 wscf-api 映射到本机
ssh -N -L 8000:127.0.0.1:8000 -L 8080:127.0.0.1:8080 xb@192.168.1.142

# 2) config.yaml 保持默认即可
#    llm.base_url: http://127.0.0.1:8000/v1
#    console.api_base: http://127.0.0.1:8080
```

也可以只把 LLM 映射到本地，在本机跑自己的 `app.main`（需先安装 `requirements.txt` 中除 vllm/torch 外的依赖）。此时 `asr/emotion/vector` 的 `model_dir` 在本机不存在，`/v1/health` 会显示未就绪，文本注入会退化为“规则 + LLM”路径：ASR、声学情绪与黑话向量证据缺失，但硬信号与关键词判级仍然可用。要验证完整证据链，请在判断机 .142 上运行。

常用环境变量：

```bash
WSCF_CONFIG=/path/to/config.yaml          # 指定配置文件
WSCF_LLM_BASE_URL=http://127.0.0.1:8000/v1
WSCF_DB_PATH=/path/to/wscf.db
WSCF_MEDIA_ROOT=/path/to/clips
WSCF_ASR_DEVICE=cpu                       # 固定 cpu，不建议改
CENTER_API_URL=http://127.0.0.1:8080      # 只影响看板
```

### 6.3 自检与演示对照

```bash
# 只查目录/接口，不加载模型（秒级）
python scripts/smoke.py --quick

# 真实加载 ASR/情绪/bge-m3，并做一次 LLM 推理
python scripts/smoke.py

# 24 条样例逐条注入，打印 expected vs actual；全部一致时退出码 0
python scripts/ingest_demo.py --url http://127.0.0.1:8080 --delay 0.3
```

### 6.4 已知边界

- 鉴权未实现，按部署文档由内网白名单/防火墙限制；`/v1/rules` 的“管理员”角色需在网关层补。
- 业务服务单 worker；多 worker 会破坏 LLM 并发 1 与进程内 SSE。
- 情绪默认走个人基线偏离（.156 边缘计算），不再要求 emotion2vec 权重；`emotion` 健康字段与旧适配器仅在 legacy 模式相关。
- 演示文本直推没有音频，因此声学情绪证据为空；音频样例由 .156 边缘带 `text`/`emotion` 上报。
- `/v1/analyze` 采用“生成新线索 + ledger 记 escalated”的方式，保留原始线索，不做覆盖式回写。
- 本地桩测试覆盖规则路径；真实模型效果需在中心执行 `smoke.py` 与 `ingest_demo.py` 复核。
- 相对路径（`db.path`、`media.root`、`vector.index_dir`）相对**启动进程的工作目录**解析；建议在 `~/wscf` 下启动，或在 `config.yaml` 中写绝对路径（示例已改为 `~/wscf/data/...`），也可用 `WSCF_BASE_DIR` 固定基准目录。
