# 数据模型

状态：已定稿 | 版本：1.2 | 更新：2026-12-02 | 责任人：后端组

相关文档：[api-contract.md](api-contract.md) · [adr/0004](adr/0004-middleware-slimming.md)

> **2026-12-05 更新**：数据库正在切到**唯一 PostgreSQL**（PG 在 wscf-node .156），最终删除 SQLite。
> PG 权威 DDL 见 [scripts/pg/schema_core.sql](../scripts/pg/schema_core.sql)（core schema，14 张表：本文 11 张 + staff/devices/pushes/acks 中已含 + transcripts/suppressed），
> 迁移方案见 [pg-only-migration.md](pg-only-migration.md)。**不用达梦（DM8）**。
>
> 下文 DDL 为 SQLite 时代的原稿（schema v4），字段语义仍有效，但类型/自增/索引以 PG 版为准。
>
> **2026-12-06 更新（判级 v3 规划）**：
> - 唯一 PostgreSQL 已落地：`wscf_portal` 在 wscf-node .156（`core` + `public`）；SQLite 已归档（`/home/wscf/backup/wscf.db.archived-p4-*`），仅作回滚材料。
> - 已生效：`portal-ingest` 读 `core` 增量写 `public` 投影（`WSCF_INGEST_SOURCE=postgres`，游标 `public.ingest_state`）；portal 登录读 `core.users`（`WSCF_PORTAL_ACCOUNT_SOURCE=auto`）。
> - **规划中（未实施，见 [grading-model.md](grading-model.md)）**：
>   - `clue` 增 `context_refs`(JSONB，前后句引用) / `audio_ref` / `grade_status`（待复核/已复核） / `session_id` / `demo`；
>   - `message` 不再展示等级（历史数据保留），实时消息只含转写/情绪/声学标签；
>   - `evidence` 记录因子贡献（语义/硬信号/声学/持续情绪/软词/黑话/时间）；
>   - 历史线索保留并标「旧规则」，不参与 v3 统计。

MVP 使用 SQLite 单文件数据库，路径由配置项 `db.path` 指定。正式版迁移 PostgreSQL 时保持表名与字段语义不变。

## 1. 表结构

### 1.1 events：原始事件

```sql
CREATE TABLE events (
  event_id    TEXT PRIMARY KEY,
  ts          INTEGER NOT NULL,
  node_id     TEXT NOT NULL,
  box_id      TEXT NOT NULL,
  type        TEXT NOT NULL,
  trigger     TEXT NOT NULL,
  score       REAL NOT NULL,
  clip_ref    TEXT NOT NULL,
  duration_ms INTEGER NOT NULL,
  energy_db   REAL,
  payload     TEXT NOT NULL,   -- 完整原始 JSON
  created_at  INTEGER NOT NULL
);
CREATE INDEX idx_events_ts ON events(ts);
CREATE INDEX idx_events_node ON events(node_id, ts);
```

### 1.2 clues：线索

```sql
CREATE TABLE clues (
  clue_id          TEXT PRIMARY KEY,
  ts               INTEGER NOT NULL,
  node_id          TEXT NOT NULL,
  room             TEXT,
  risk_dir         TEXT NOT NULL,   -- suicide | self_harm | assault | none
  confidence       TEXT NOT NULL,   -- high | medium | low
  level            INTEGER NOT NULL,-- 1 | 2 | 3
  status           TEXT NOT NULL,   -- new | reviewing | closed | dismissed
  suggested_action TEXT,
  is_conclusion    INTEGER NOT NULL DEFAULT 0,  -- 恒为 0
  model_tag        TEXT,
  chair_summary    TEXT,
  round            INTEGER NOT NULL DEFAULT 1,
  event_ids        TEXT NOT NULL,   -- JSON 数组
  review_result    TEXT,            -- 民警复核结论
  risk_bearing     INTEGER NOT NULL DEFAULT 0,  -- 1=带风险证据（参与累计积分），v3 新增
  reviewed_by      TEXT,
  reviewed_at      INTEGER,
  created_at       INTEGER NOT NULL
);
CREATE INDEX idx_clues_ts ON clues(ts DESC);
CREATE INDEX idx_clues_level ON clues(level, status);
```

### 1.3 evidence：证据项

```sql
CREATE TABLE evidence (
  eid          TEXT PRIMARY KEY,
  clue_id      TEXT NOT NULL REFERENCES clues(clue_id),
  modality     TEXT NOT NULL,   -- text | acoustic | physiology | context
  etype        TEXT NOT NULL,
  proposition  TEXT NOT NULL,
  reliability  REAL NOT NULL,
  audio_seg    TEXT,
  video_seg    TEXT,
  created_at   INTEGER NOT NULL
);
CREATE INDEX idx_evidence_clue ON evidence(clue_id);
```

### 1.4 votes：审核投票

```sql
CREATE TABLE votes (
  clue_id      TEXT NOT NULL REFERENCES clues(clue_id),
  round        INTEGER NOT NULL,
  reviewer     TEXT NOT NULL,   -- a | b | c
  decision     TEXT NOT NULL,   -- support | oppose | abstain
  conf         REAL NOT NULL,
  reason       TEXT NOT NULL,
  objection    TEXT,
  resolved     INTEGER NOT NULL DEFAULT 0,
  created_at   INTEGER NOT NULL,
  PRIMARY KEY (clue_id, round, reviewer)
);
```

### 1.5 ledger：台账

```sql
CREATE TABLE ledger (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  ts           INTEGER NOT NULL,
  clue_id      TEXT NOT NULL,
  level        INTEGER NOT NULL,
  action       TEXT NOT NULL,   -- created | pushed | reviewed | closed | escalated
  actor        TEXT,
  detail       TEXT,
  created_at   INTEGER NOT NULL
);
CREATE INDEX idx_ledger_ts ON ledger(ts DESC);
```

### 1.6 rules：词库与阈值

```sql
CREATE TABLE rules (
  version      TEXT PRIMARY KEY,
  kind         TEXT NOT NULL,   -- keyword | slang | threshold
  content      TEXT NOT NULL,   -- JSON
  active       INTEGER NOT NULL DEFAULT 0,
  published_at INTEGER NOT NULL,
  note         TEXT
);
```

### 1.7 audit：操作审计

```sql
CREATE TABLE audit (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  ts           INTEGER NOT NULL,
  actor        TEXT NOT NULL,
  op           TEXT NOT NULL,
  target       TEXT,
  detail       TEXT
);
CREATE INDEX idx_audit_ts ON audit(ts DESC);
```

## 2. 留存策略

| 数据 | 位置 | 保留期 | 说明 |
|---|---|---|---|
| 音频切片 | 边缘本地目录 | 7 天滚动 | AES-256-GCM 加密，不外导 |
| 音频切片（中心） | 中心本地目录 | 与线索同周期 | 仅 L1 与指定 L2 保留 |
| events | SQLite | 90 天 | 超期归档后删除 |
| clues / evidence / votes | SQLite | 3 年 | 仅 L1 与指定 L2 |
| ledger | SQLite | 3 年 | 台账 |
| audit | SQLite | >= 6 个月 | 等保要求 |
| 转写文本 | SQLite（evidence 内） | 3 年 | 不回写边缘 |

> 边缘缓存 7 天意味着超过 7 天的片段无法回溯。如需更长证据留存，须单独立项，不能靠就地延长缓存实现。

## 3. 迁移到 PostgreSQL 的注意点

| 项 | SQLite | PostgreSQL |
|---|---|---|
| 自增主键 | `INTEGER PRIMARY KEY AUTOINCREMENT` | `BIGSERIAL` |
| 时间类型 | INTEGER（毫秒） | 保持 BIGINT，不改为 timestamptz，避免精度语义变化 |
| JSON 字段 | TEXT | 可改 JSONB，但接口仍返回原字符串 |
| 并发写 | 单写者 | 需加连接池与事务边界 |

## 4. 数据量估算（单监区试点）

| 项 | 估算 |
|---|---|
| 日事件数 | 30 - 60 |
| 日线索数 | 5 - 15 |
| 日音频切片 | 30 - 60 个，单个约 120KB（4 秒 16kHz 单声道压缩） |
| 日增音频体积 | 4 - 8 MB |
| 7 天边缘占用 | < 60 MB |
| 日增数据库体积 | < 1 MB |

---

## 5. 分级推送相关表（2026-11-26 新增，DB `user_version=2`）

> 代码里实际建了 4 张表：`staff` / `devices` / `pushes` / `acks`。
> 早期本文只记录了 7 张（events/clues/evidence/votes/ledger/rules/audit），这 4 张是后加的。
> 旧库启动时由幂等 DDL 自动补建并升版本，无需手工迁移。
>
> **v3（2026-11-27）**：`clues` 增加 `risk_bearing`（1=带风险证据，参与累计积分）。
>
> **v4（2026-11-27）**：新增 `suppressed` 表——黑话命中但语义判断为正常语境的**留档**，
> 不生成线索、不推送、不进台账，只供事后统计（如「这个点位说过几次开饭」）。
> 旧库启动时自动 `ALTER TABLE` 补列，历史行默认 0（不参与累计）。
> 这样设计的原因：累计积分只该统计「有风险信号」的线索；否则一次真实 L1 之后，
> 同监室的日常话语会被累计分带着升级（实测出现过「今天天气不错」被判 L1）。

### 5.1 staff：人员与角色

```sql
CREATE TABLE IF NOT EXISTS staff (
  staff_id   TEXT PRIMARY KEY,
  name       TEXT NOT NULL,
  role       TEXT NOT NULL,   -- duty_officer / shift_leader / command_center / medical / maintenance
  phone      TEXT,
  on_duty    INTEGER NOT NULL DEFAULT 1,
  created_at INTEGER NOT NULL
);
```

| 角色值 | 中文 | 接收范围 |
|---|---|---|
| `duty_officer` | 值班民警 | L1 强提醒 + L2 静默 |
| `shift_leader` | 带班领导 | L1 强提醒 |
| `command_center` | 指挥中心 | 仅升级到达 |
| `medical` | 医护岗 | 专项：体征异常无语音 |
| `maintenance` | 设备维护岗 | 专项：防拆事件 |

### 5.2 devices：设备与推送令牌

```sql
CREATE TABLE IF NOT EXISTS devices (
  device_id  TEXT PRIMARY KEY,
  staff_id   TEXT NOT NULL REFERENCES staff(staff_id),
  platform   TEXT NOT NULL,          -- android / web
  token      TEXT NOT NULL UNIQUE,   -- App 注册后拿到，WS 连接时携带
  last_seen  INTEGER,
  created_at INTEGER NOT NULL
);
```

### 5.3 pushes：推送与升级记录

```sql
CREATE TABLE IF NOT EXISTS pushes (
  push_id    TEXT PRIMARY KEY,
  clue_id    TEXT NOT NULL,
  level      INTEGER NOT NULL,
  target     TEXT NOT NULL,          -- 角色或 staff_id
  status     TEXT NOT NULL,          -- pending / acked / escalated / expired
  payload    TEXT NOT NULL,          -- 推送内容 JSON（不含原始音频）
  created_at INTEGER NOT NULL,
  acked_at   INTEGER,
  acked_by   TEXT,
  escalated  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_pushes_status ON pushes(status, level, created_at);
```

状态机：

```text
pending --签收--> acked
   |                 
   +--60s 未签收--> escalated --180s--> 指挥中心推送 --300s--> expired
```

### 5.4 acks：签收明细

```sql
CREATE TABLE IF NOT EXISTS acks (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  push_id    TEXT NOT NULL,
  staff_id   TEXT NOT NULL,
  action     TEXT NOT NULL,          -- accept / dismiss
  note       TEXT,
  ts         INTEGER NOT NULL
);
```

约束：**同一 `push_id` 只有一行**（重复签收为幂等更新，不会新增行）。

### 5.6 suppressed：黑话留档（v4 新增）

```sql
CREATE TABLE IF NOT EXISTS suppressed (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  ts         INTEGER NOT NULL,
  node_id    TEXT NOT NULL,
  room       TEXT,
  reason     TEXT NOT NULL,   -- 为什么跳过（如「语义判断为正常语境」）
  terms      TEXT NOT NULL,   -- JSON 数组：命中的黑话词
  transcript TEXT,            -- 转写原文，便于事后查「说过什么」
  kws        TEXT,            -- JSON 数组：边缘关键词命中
  created_at INTEGER NOT NULL
);
CREATE INDEX idx_suppressed_ts ON suppressed(ts DESC);
CREATE INDEX idx_suppressed_node ON suppressed(node_id, ts DESC);
```

| 特性 | 说明 |
|---|---|
| 与 clues 的区别 | **不是线索**：不推送、不进看板线索列表、不进台账 |
| 用途 | 事后统计与回溯（按词/按点位/按时间） |
| 查询 | `GET /v1/suppressed?limit=&node_id=&since_s=` |

### 5.5 与旧表的关系

| 关系 | 说明 |
|---|---|
| `pushes.clue_id` → `clues.clue_id` | 一条线索可对应多条推送（不同角色/升级） |
| `acks.push_id` → `pushes.push_id` | 一条推送一条签收记录 |
| `devices.staff_id` → `staff.staff_id` | 一个人员可注册多台设备 |

## 6. PostgreSQL portal 库（2026-12-02）

前后端分离后新增独立库 `wscf_portal`（中心机 127.0.0.1:5432），**与流水线 SQLite 分离**：portal 只读同步 SQLite 的 transcripts/clues/rules，不回写原库。

### 情绪倾向字段（v10，2026-12-04）

| 库 | 表.列 | 说明 |
|---|---|---|
| SQLite（流水线） | `transcripts.emotion_detail` TEXT | 情绪五分类 JSON（`app.emotion_profile.build_detail`）：primary/confidence/ranking/evidence/dims/deviation/level |
| PostgreSQL（portal） | `message.emotion_detail` JSONB | 由 ingest 从 transcripts 原样同步；大屏/后台读取 |

- 迁移：SQLite 由 `app/db.py` 启动时 `PRAGMA`/ALTER 自动补列（user_version=10）；
  PG 用 `app/portal/sql/migrate_v3.sql`，portal 启动也会 `ADD COLUMN IF NOT EXISTS` 兜底。
- 设备基线文件：`sy_data/emotion_baselines/<sha1(key)[:20]>.json`（key=device.node_id），
  一台设备一份，由设备管理页或 /live 校准，流水线只读。

| 表 | 说明 | 关键约束 |
|---|---|---|
| prison_area | 监区 | code 未删除内唯一；deleted_at 软删 |
| staff / staff_area | 狱警 / 狱警↔监区（多对多） | police_no 未删除内唯一 |
| inmate | 犯人 | inmate_no 未删除内唯一；area_id → prison_area |
| device | 拾音终端 | device_sn / ip_address / node_id 未删除内唯一；inmate_id 未删除内唯一（设备↔犯人 1:1）；新增/改 IP 时 node_id=ip_address |
| message | 消息（转写 / 线索合成） | (source, source_id) 唯一；level 1/2/3；slang JSONB；is_read |
| verdict | 三级判断（clues 镜像） | clue_id 主键；软删犯人关联过滤 |
| slang | 黑话词库（从 SQLite rules 同步） | term 主键 |
| model_service | 6 个模型元数据 | code 主键 |
| ingest_state | SQLite 同步游标 | key 主键 |
| audit_log | 管理端写操作审计 | - |

DDL：[`app/portal/sql/schema.sql`](../app/portal/sql/schema.sql)；迁移：[`migrate_v2.sql`](../app/portal/sql/migrate_v2.sql)；部署与数据清空见 [portal.md](portal.md)。
