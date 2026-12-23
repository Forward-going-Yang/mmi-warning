# 监所管理 Portal（前后端分离）

状态：已上线（2026-12-02；2026-12-07 重构 / 2026-12-08 SSE 与解释面板）｜wscf-node .156：后台 8501 / 大屏 8502 / PostgreSQL `wscf_portal`

本文件是新增的前后端分离 portal 的架构、部署与运维说明。原有 `wscf-api`(8080) / `vllm`(8000) / 数据流水线**不改动**；原 Streamlit 值班看板（8501）在本期切换为 portal 后台后停用。

## 1. 拓扑与端口

```
浏览器 ──8501──▶ wscf-portal-admin   .156 后台：模型上线 + 声线基准 + 黑话注入 + 管理
浏览器 ──8502──▶ wscf-portal-screen  .156 大屏：监室树 + 消息 + 线索 + 解释面板
                    │
                    ├─▶ PostgreSQL 127.0.0.1:5432/wscf_portal（唯一库，同机）
                    ├─▶ wscf-api 192.168.1.142:8080（判级流水线；/v1/health 探测、/v1/stream SSE）
                    ├─▶ 边缘 127.0.0.1:8765（模型状态探测；边缘与 portal 同机）
                    └─▶ ingest 读 PostgreSQL core 增量 → 写 public 投影（SQLite 仅账号/旧源回退）
```

| 服务 | 端口 | 单位 | 说明 |
|---|---|---|---|
| wscf-portal-admin | 8501 | `deploy/wscf-portal-admin.service` | FastAPI + admin SPA |
| wscf-portal-screen | 8502 | `deploy/wscf-portal-screen.service` | FastAPI + screen SPA |
| wscf-portal-ingest | - | `deploy/wscf-portal-ingest.service` | 读 core 增量 → 写 public 投影（WSCF_INGEST_SOURCE=postgres）；SQLite 仅作账号源/旧源回退 |
| postgresql | 127.0.0.1:5432 | 系统单元 | 新库，仅本机监听 |
| wscf-console（旧） | 8501 | 停用 | Streamlit 值班看板，保留单元便于回滚 |

ufw（.156）：对内网 192.168.1.0/24 放行 8502/8501。

大屏实时刷新为 SSE：`GET /api/screen/stream` 由 portal 代理中心 `/v1/stream`，上游事件统一改写为 `screen.changed`；前端收到后重拉 `/api/screen/state`。断线后指数退避重连（1s 起、上限 15s），期间回退 1s 轮询；页面隐藏时关闭连接。

![后台 · 模型上线状态](screenshots/portal-admin-models.png)

![前台 · 三栏大屏](screenshots/portal-screen.png)

## 2. 目录

```
app/portal/                 后端（FastAPI）
  main.py                   create_app()：/api 路由 + SPA 静态托管（WSCF_PORTAL_MODE=admin|screen）
  config.py                 env 配置
  db.py                     psycopg3 连接池
  auth.py                   登录（复用 app/auth.py 的 JWT；账号优先 PG core.users，SQLite 回退）
  api/                      health/auth/models/staff/areas/inmates/devices/screen/clues/clues_related/tree/rules/emotion_live
  ingest.py                 读 PostgreSQL core 增量 → 写 public 投影（python -m app.portal.ingest）
  dev_seed.py               仅本地开发用的消息种子（python -m app.portal.dev_seed；生产不执行）
  sql/schema.sql            建表 DDL（含 cell 监室表，启动自动补迁移）
  sql/seed.sql              监区/狱警/犯人/设备/模型元数据种子
web/                        前端 pnpm workspace
  apps/admin/               后台（React 18 + TS + Vite + Ant Design 5）
  apps/screen/              大屏（React 18 + TS + Vite + 手写暗色 CSS）
  packages/shared/          共享类型、配色、API 客户端
web-dist/                   部署到中心机的构建产物（admin/ screen/，git 不跟踪）
deploy/wscf-portal-*.service  systemd 单元；deploy/wscf-slang-sync.* 黑话语料跨机同步
scripts/portal/install_center.sh   中心机一次性安装（PG + 建库 + 单元 + ufw）
scripts/portal/package_web.sh      开发机构建 + 打包 dist
scripts/portal/smoke_test.sh       部署后冒烟；scripts/sync-slang-to-api.sh 手工同步语料
docs/portal-api.md          接口契约（权威，§12 为 2026-12-07 后新增接口）
```

## 3. 数据

- 新库 `wscf_portal`：`prison_area`、`cell`、`staff`、`staff_area`、`inmate`、`device`、`message`、`verdict`、`slang`、`model_service`、`ingest_state`、`audit_log`（12 表）。
- 关系：狱警 N─M 监区；监区 1─N 监室；监室 1─N 犯人（`inmate.cell_id`，保留 `room` 文本兼容）；犯人 1─1 设备（部分唯一索引强制，设备 `node_id` 对齐采集节点）；犯人 1─N 消息；消息来自设备；`verdict` 是线索镜像。
- `ingest` 已切到 PG 源（`WSCF_INGEST_SOURCE=postgres`）：读 `core` 增量（`transcripts` / `clues` / `rules`）写 `public` 投影；游标存 `public.ingest_state`。SQLite 仅作账号源/旧 ingest 源回退。
- 基础种子：`app/portal/sql/seed.sql`（监区/狱警/犯人/设备/6 个模型元数据）；`python -m app.portal.dev_seed` 仅用于本地开发验收（约 30 条消息，重复执行幂等），**生产不执行**。
- 生产线索来自 ingest 回填的真实转写/线索与现场音频；`app/portal/sql/seed.sql` 只提供监区/狱警/犯人/设备/模型元数据基础数据（可重复执行）。
- 清理开发库演示数据：`TRUNCATE message, verdict RESTART IDENTITY CASCADE;` 后重启 ingest 会重新回填真实数据（仅限开发/验证库）。

### 3.1 设备与犯人（v2，2026-12-02）

- 设备统一为**拾音终端**（`type=microphone`），一台设备 ↔ 一名犯人（数据库部分唯一索引强制 1:1）。
- 每台设备有固定 `ip_address`；`node_id` 缺省等于 `ip_address`，也可显式填写现场固件上报的节点标识（如 `cell-07-bed-01`）；改 IP 且未显式指定时同步为新 IP；
  DV-001~003 保留历史 `node_id`（`cell-07-bed-01` 等），ingest 同时按 `node_id` 与 `ip_address` 解析设备。
- 设备、犯人、监区、狱警全部支持新增/编辑/删除；删除为**软删**（`deleted_at`），历史消息不丢，编号/IP 在软删后可复用。
- 写操作仅 `root` / `leader`，全部记 `audit_log`；删除监区有引用返回 409 `E_AREA_IN_USE`，
  删除仍绑设备的犯人返回 409 `E_INMATE_HAS_DEVICE`；设备↔犯人绑定冲突返回 409 `E_BINDING_CONFLICT`。
- 大屏设备在线状态：该设备最近 10 分钟有消息 → 在线，否则离线（ingest 按 `message.device_id` 统计）。

### 3.2 模型上线页交互（v2；2026-12-07 起自动轮询）

- 进入页面即轮询 `GET /api/models/status`（默认 30s，页面隐藏时暂停）；首次加载不再固定「未上线」。
- 单卡仍可点「上线」强制检测：`/api/models/status?force=1`（跳过 3 秒缓存）→ 服务在跑显示「已上线」绿，否则红 + 原因。
- 「一键上线」按顺序逐卡检测；顶部汇总「已上线 n / 6」。
- `model_service` 表不可用时回退内置 6 条模型元数据。

![模型默认未上线](screenshots/portal-models-default.png)

![设备管理](screenshots/portal-devices.png)

### 3.2.1 音频回听（P4，2026-12-06）

- 大屏线索卡 ▶ 调 `GET /api/clues/{id}/audio`：portal 用 `WSCF_EDGE_API`（默认 127.0.0.1:8765）代理边缘
  `GET /v1/clips/<clip_ref>`，成功后回写 `public.audit_log`（action=audio.play，screen 模式 actor=screen）。
- 鉴权：边缘要求 `X-Edge-Token` 与 `WSCF_EDGE_CLIP_TOKEN` 一致（未配置时退回 allow_cidrs 白名单）；
  portal 进程需配置同一个 token。
- clip_ref：优先 `core.clues.audio_ref`，为空用 `event_ids[0] → core.events.clip_ref` 兜底；缓存保留 7 天，
  过期/缺失返回 404（E_AUDIO_NOT_FOUND / E_AUDIO_EXPIRED），前端 toast 提示。

### 3.2.2 声线基准 / 黑话注入 / 监室（2026-12-07）

- 声线基准（`/voice`）：设备下拉 → 基线四维/质量/样本/绑定犯人；支持上传 WAV 或调板子录制 6s（`POST /api/devices/{id}/record-baseline`，`WSCF_RECORD_API` 默认回退 `WSCF_EDGE_API`）。
- 黑话注入（`/slang`）：表格列出 黑话/解释/操作；`GET/POST/PUT/DELETE /api/rules/slang`，写操作仅 root，原子写 + 备份 + 审计；**仅做展示注释，不参与判级（0 分）**；写入 `.156 config/slang_terms.json`，由 `wscf-slang-sync.timer` 同步到 .142。
- 监室（`/manage/areas` 内）：新表 `public.cell`（area_id/name/capacity/status）；启动按 `inmate.area_id+room` 幂等回填，`inmate.cell_id` 关联；保留 `room` 文本兼容。

## 3.3 使用与呈现（判级 v3，已上线 2026-12-08）

判级 v3 已在 .142 以 `grading.mode=context` 运行（2026-12-08 校验）；硬信号 9 条、L2 门槛 55、黑话 0 分注释、时间/季节不参与。规则与权重权威见 [grading-model.md](grading-model.md)。

| 区域 | 呈现 | 说明 |
|---|---|---|
| 实时消息（左栏/中栏） | 转写 + 情绪徽标 + 声学 chips（尖叫/撞击等），**不显示 L1/L2/L3** | 快路径，不等 LLM；SSE 变更通知后重拉 state |
| 监室树（左栏） | 监区 → 监室 → 犯人 折叠树（`GET /api/tree`，30s 轮询）；选中范围后按 area/cell/inmate 过滤消息与线索 | 8501/8502 数据同源 |
| 线索卡（右栏） | 等级 / 风险方向 / 人·监室·时间 / 状态 / 依据 / 上下文展开 / 播放 / 定位 / 已复核 | 慢路径，LLM 异步判级 |
| 解释面板（底部） | 判断摘要、**7B/4B 双模型结论/一致性/原文引用**、因子权重占比、上下文句、相关消息逐条播放；模型分歧提示人工复核 | 数据来自 `GET /api/clues/{id}/related`，无证据时降级提示 |
| 交互 | 点线索卡 → 只显示相关消息（触发/证据）并高亮；播放音频（边缘保留 7 天）；标记已复核 | 播放写 audit_log（见 §3.2.1） |
| 筛选 | 监区 / 监室 / 犯人 / 等级 / 状态（全部/待复核/已复核）/ **仅新线索(v3)** | 状态/等级默认「全部」；「仅新线索」默认开启（页面初始即 `only_new=1`，只取 `grade_status` 非空的新规则线索），可手动关闭 |
| 黑话注入页（后台） | 黑话/解释 CRUD（写仅 root）+ 语料跨机同步 | **仅展示注释，0 分，不参与判级** |

### 3.3.1 接口与配置（P3/P4/P5 + 2026-12-07/08 增量）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/clues` | 查询参数 `status=pending\|reviewed\|closed\|all`、`level=1\|2\|3`、`room`、`area_id`、`cell_id`、`inmate_id`、`only_new=1`、`limit`；`only_new=1` 见上表 |
| GET | `/api/clues/{id}` | 线索详情：等级/风险方向/依据/上下文/证据/音频可用性/复核状态 |
| GET | `/api/clues/{id}/related` | 解释面板数据：factors/相关消息/context_refs/audio_url；证据 proposition 内含 7B/4B 结论与原文引用 |
| POST | `/api/clues/{id}/review` | 复核/关闭（`status=reviewed\|closed`）：screen 模式免登录（actor=screen），admin 模式需 JWT；写 `audit_log` |
| GET | `/api/clues/{id}/audio` | 代理边缘 `GET /v1/clips/<clip_ref>` 回放；audit_log `action=audio.play`（actor=screen 或 police_id）；边缘 404/410 统一映射为 404（不存在/过期，`E_AUDIO_NOT_FOUND`/`E_AUDIO_EXPIRED`），403/5xx/不可达 502 |
| GET | `/api/screen/state` | 大屏状态：顶层 `clues`（待复核 30 条）+ `messages[].clue_id`/`acoustic_tags`；支持 area_id/cell_id/inmate_id 过滤 |
| GET | `/api/screen/stream` | **SSE 变更通知**：代理中心 `/v1/stream`，事件统一为 `screen.changed`；前端收到后重拉 state（断线回退轮询） |
| GET | `/api/tree` | 监区→监室→犯人树（免登录） |
| GET/POST/PUT/DELETE | `/api/cells` | 监室 CRUD（读免登录，写 root/leader；有犯人 409 E_CELL_NOT_EMPTY） |
| GET/POST/PUT/DELETE | `/api/rules/slang` | 黑话 CRUD（meaning/条件；写仅 root；原子写 + 备份 + 审计）；**只做注释，0 分** |

> 权威契约见 [portal-api.md](portal-api.md)（§12 为 2026-12-07 重构新增接口）。

env（详见 §3.2.1/§3.2.2 与 [deployment.md](deployment.md) §8/§9）：

| 变量 | 位置 | 说明 |
|---|---|---|
| `WSCF_CENTER_API` | portal `config/portal.env` | 中心 API 基址（默认 `http://192.168.1.142:8080`）；探测 `/v1/health`、SSE 代理 `/v1/stream` |
| `WSCF_CENTER_STREAM_CONNECT_TIMEOUT` / `WSCF_CENTER_STREAM_READ_TIMEOUT` / `WSCF_CENTER_STREAM_MAX_S` | portal env（可选） | SSE 代理连接/空闲读/单连接最长存活（默认 3/30/600 秒） |
| `WSCF_EDGE_API` | portal `config/portal.env` | 边缘 API 基址，音频代理默认 `http://127.0.0.1:8765` |
| `WSCF_EDGE_CLIP_TOKEN` | 边缘与 portal 配同一值（env，不入库） | 边缘未配置时退回 `ingest.allow_cidrs` 白名单；portal 用 `X-Edge-Token` 透传 |
| `WSCF_RECORD_API` | portal env | 声线基准页「板子录制」目标（默认回退 `WSCF_EDGE_API`） |

## 4. 部署（开发机 → 中心机 wscf-node .156）

前置：开发机有 Node/pnpm；中心机可由 `wscf@192.168.1.156` 登录并具备 sudo。

### 4.1 开发机构建前端

```bash
bash scripts/portal/package_web.sh      # 产物 .deploy/web-dist.tar.gz
```

### 4.2 分发代码（沿用 docs/deploy-workflow.md 的 bundle 流程）

```bash
git add -A && git commit -m "feat(portal): ..."
mkdir -p .deploy && git bundle create .deploy/wscf.bundle --all
# 上传 .deploy/wscf.bundle 与 .deploy/web-dist.tar.gz 到 ~/wscf/deploy/
```

中心机 .156：

```bash
cd ~/wscf
git fetch ~/wscf/deploy/wscf.bundle master
git reset --hard FETCH_HEAD
tar xzf ~/wscf/deploy/web-dist.tar.gz -C ~/wscf     # 解出 ~/wscf/web-dist/{admin,screen}
```

### 4.3 一次性安装（首次）

```bash
sudo bash ~/wscf/scripts/portal/install_center.sh
```

脚本做：安装 PostgreSQL（Arch `postgresql`）、initdb、建 `wscf` 角色与 `wscf_portal` 库、建表+种子、写 `config/portal.env`（600，含随机口令）、安装三个 systemd 单元、ufw 放行 8502、停用 wscf-console、启动 portal。

### 4.4 日常升级

```bash
# 中心机 .156
cd ~/wscf && git fetch ~/wscf/deploy/wscf.bundle master && git reset --hard FETCH_HEAD
tar xzf ~/wscf/deploy/web-dist.tar.gz -C ~/wscf
# 有数据库变更时先跑迁移（scripts/portal/install_center.sh 也会自动跑 migrate_*.sql）
set -a; . config/portal.env; set +a
psql "$WSCF_PORTAL_DSN" -v ON_ERROR_STOP=1 -f app/portal/sql/schema.sql
psql "$WSCF_PORTAL_DSN" -v ON_ERROR_STOP=1 -f app/portal/sql/migrate_v2.sql
psql "$WSCF_PORTAL_DSN" -v ON_ERROR_STOP=1 -f app/portal/sql/migrate_v3.sql   # 2026-12-04：message.emotion_detail
sudo systemctl restart wscf-portal-admin wscf-portal-screen wscf-portal-ingest
bash scripts/portal/smoke_test.sh 127.0.0.1
```

> 2026-12-07 起 `schema.sql` 含 `public.cell`（监室）表；portal 启动时也会自动执行 cell 表/列迁移与回填（失败 30s 重试），手工执行同样安全。

## 5. 运维

```bash
systemctl status wscf-portal-admin wscf-portal-screen wscf-portal-ingest
journalctl -u wscf-portal-admin -f            # 或 tail -f ~/wscf/logs/portal-admin.log
journalctl -u wscf-portal-ingest -f
curl -s http://127.0.0.1:8501/api/health
curl -s http://127.0.0.1:8502/api/screen/state | head -c 500
curl -s http://127.0.0.1:8502/api/tree | head -c 300          # 监室树
curl -sN --max-time 2 http://127.0.0.1:8502/api/screen/stream | head -5   # SSE（event: screen.changed）
psql "postgresql://wscf:***@127.0.0.1:5432/wscf_portal" -c "select count(*) from message;"
```

### 回滚到旧 Streamlit 看板

```bash
sudo systemctl disable --now wscf-portal-admin wscf-portal-screen wscf-portal-ingest
sudo systemctl enable --now wscf-console
# 8501 恢复为 Streamlit；8502 不再监听
```

### 常见问题

| 现象 | 判断/处理 |
|---|---|
| 8501 打不开 | `ss -lnt \| grep 8501`；看 portal-admin 日志；确认 wscf-console 已停用 |
| 大屏无消息 | `systemctl status wscf-portal-ingest`；查 PG `message` 行数；确认 `WSCF_INGEST_SOURCE=postgres`、`ingest_state` 游标是否已到最新 |
| 模型页全部离线 | 判断机 `curl 192.168.1.142:8080/v1/health`；边缘 `curl 127.0.0.1:8765/health`；检查 `config/portal.env` 的 URL |
| 登录失败 | 账号在 PG `core.users`（900001/123456 等，`WSCF_PORTAL_ACCOUNT_SOURCE=auto`）；本地 dev 用 `WSCF_PORTAL_DEV=1` 回退账号 |
| PG 连不上 | `systemctl status postgresql`；`pg_isready -h 127.0.0.1 -p 5432`；DSN 在 `config/portal.env`（勿提交 git） |

## 6. 验收清单

- [ ] `http://192.168.1.156:8501` 登录（900001/123456）→ 模型上线页进入即轮询（30s），6 个模型状态正确
- [ ] 管理页：狱警（脱敏）→监区→监室→犯人→设备逐级可见；监室 CRUD 可用；声线基准页显示真实基线；黑话注入页可增删改查（仅 root 写）并落盘
- [ ] `http://192.168.1.156:8502` 大屏：左栏监室树联动、中栏实时消息（无等级）、右栏线索卡/筛选（监区/监室/犯人/等级/状态/仅新线索）、点线索只看相关消息并高亮
- [ ] 底部解释面板：判断摘要、7B/4B 结论/一致性/原文引用、因子占比、上下文、逐条播放；关闭恢复全部消息
- [ ] SSE：`/api/screen/stream` 返回 `event: screen.changed`，新消息秒级出现；断线自动回退轮询
- [ ] 线索回听：点 ▶ 可播放（边缘 7 天内）；过期/缺失 toast 区分；`public.audit_log` 有 `audio.play` 记录
- [ ] 重启中心机后 portal 三服务 + PostgreSQL 自启；smoke_test 通过
- [ ] 旧 8080 流水线不受影响（`/v1/health` 正常、线索照常产生）
## 7. 上线记录（2026-12-02）

| 项 | 结果 |
|---|---|
| 中心机代码 | `git rev-parse HEAD` 与开发机一致（部署时 HEAD，见 git log） |
| 服务 | wscf-portal-admin / wscf-portal-screen / wscf-portal-ingest / postgresql 全部 active；wscf-console disabled |
| 端口 | 8501（后台 SPA+API）、8502（大屏 SPA+API）监听 0.0.0.0；.142 的 8080/8000 原服务不受影响 |
| 防火墙 | ufw 新增 8502/tcp 仅内网 192.168.1.0/24 |
| 冒烟 | `scripts/portal/smoke_test.sh 127.0.0.1` 全绿（登录/模型/狱警/监区/犯人/设备/大屏/ETag 304） |
| 模型页 | 6/6 就绪（llm/asr/emotion/vector/kws/aed）；GPU RTX 5060 6136/8151 MiB |
| 大屏 | 36 条消息（L1=3 / L2=10 / L3=23）、7 条三级判断、黑话释义正常 |
| 登录 | 沿用中心账号 900001/123456（账号源与中心一致，同一 JWT 密钥） |

回滚：见 §5「回滚到旧 Streamlit 看板」。

### v3（2026-12-07 重构 + 2026-12-08 SSE/双模型结论）

| 项 | 结果 |
|---|---|
| 代码 | 8501/8502 前端重构 + 监室树/相关消息/黑话注入；SSE 代理与解释面板双模型结论（2026-12-08）；portal 代码与 master 一致 |
| 服务 | wscf-portal-admin / screen / ingest 三服务 active；8501/8502 返回 200 |
| 实测 | `/api/tree` 返回监区→监室→犯人；`/api/screen/stream` 返回 `screen.changed`；`/api/clues/{id}/related` 含 `7B=…；4B=…；原文引用` |
| 判级 | .142 `grading.mode=context`；硬信号 9 条、L2 门槛 55、黑话 0 分注释、时间/季节不参与 |

### v2（2026-12-02 下午，提交 5cb0947）

| 项 | 结果 |
|---|---|
| 设备/犯人 CRUD | 6 台拾音终端，固定 IP `192.168.1.101` ~ `192.168.1.106`，1:1 绑定 6 名犯人；新增/编辑/软删/绑定经中心机实测 |
| 模型页 | 打开默认 6 张全红「未上线」；点击「一键上线」6/6 变绿「全部上线」（center 6 模型 + edge 均健康，GPU 77%） |
| 真实音频链路 | 注入 6.4s WAV，`node_id=192.168.1.101`（IP 即节点标识）→ 边缘 KWS → 中心转写「救命啊，别打了…」→ L1「言语关键词」→ 大屏出现并映射到张某某（DV-001），设备状态在线 |
| 数据 | 演示/测试的 message/verdict 已清空（0 条），基础数据保留可编辑；同步游标保留，不回放旧数据 |
| 迁移 | 中心库已应用 `app/portal/sql/schema.sql` + `migrate_v2.sql` + `migrate_v3.sql`（可重复执行；portal 启动也会自动补 emotion_detail 列） |
