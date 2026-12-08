# 监所管理 Portal（前后端分离）

状态：已上线（2026-12-02）｜wscf-node .156：后台 8501 / 大屏 8502 / PostgreSQL `wscf_portal`

本文件是新增的前后端分离 portal 的架构、部署与运维说明。原有 `wscf-api`(8080) / `vllm`(8000) / 数据流水线**不改动**；原 Streamlit 值班看板（8501）在本期切换为 portal 后台后停用。

## 1. 拓扑与端口

```
浏览器 ──8501──▶ wscf-portal-admin   .156 后台：模型上线 + 管理（狱警/监区/犯人/设备）
浏览器 ──8502──▶ wscf-portal-screen  .156 前台大屏：犯人消息三栏
                    │
                    ├─▶ PostgreSQL 127.0.0.1:5432/wscf_portal（唯一库，同机）
                    ├─▶ wscf-api 192.168.1.142:8080（判级流水线；只读消费 /v1/health）
                    ├─▶ 边缘 127.0.0.1:8765（模型状态探测；边缘与 portal 同机）
                    └─▶ ingest 读 PostgreSQL core 增量 → 写 public 投影（SQLite 已归档）
```

| 服务 | 端口 | 单位 | 说明 |
|---|---|---|---|
| wscf-portal-admin | 8501 | `deploy/wscf-portal-admin.service` | FastAPI + admin SPA |
| wscf-portal-screen | 8502 | `deploy/wscf-portal-screen.service` | FastAPI + screen SPA |
| wscf-portal-ingest | - | `deploy/wscf-portal-ingest.service` | 读 core 增量 → 写 public 投影（WSCF_INGEST_SOURCE=postgres）；SQLite 已归档 |
| postgresql | 127.0.0.1:5432 | 系统单元 | 新库，仅本机监听 |
| wscf-console（旧） | 8501 | 停用 | Streamlit 值班看板，保留单元便于回滚 |

ufw（.156）：对内网 192.168.1.0/24 放行 8502/8501。

![后台 · 模型上线状态](screenshots/portal-admin-models.png)

![前台 · 三栏大屏](screenshots/portal-screen.png)

## 2. 目录

```
app/portal/                 后端（FastAPI）
  main.py                   create_app()：/api 路由 + SPA 静态托管（WSCF_PORTAL_MODE=admin|screen）
  config.py                 env 配置
  db.py                     psycopg3 连接池
  auth.py                   登录（复用 app/auth.py 的 JWT 与 SQLite users 表）
  api/                      health/auth/models/staff/areas/inmates/devices/screen/clues/demo/rules
  ingest.py                 SQLite 只读增量同步（python -m app.portal.ingest）
  dev_seed.py               本地/演示消息种子（python -m app.portal.dev_seed）
  sql/schema.sql            建表 DDL
  sql/seed.sql              监区/狱警/犯人/设备/模型元数据种子
web/                        前端 pnpm workspace
  apps/admin/               后台（React 18 + TS + Vite + Ant Design 5）
  apps/screen/              大屏（React 18 + TS + Vite + 手写暗色 CSS）
  packages/shared/          共享类型、配色、API 客户端
web-dist/                   部署到中心机的构建产物（admin/ screen/，git 不跟踪）
deploy/wscf-portal-*.service  systemd 单元
scripts/portal/install_center.sh   中心机一次性安装（PG + 建库 + 单元 + ufw）
scripts/portal/package_web.sh      开发机构建 + 打包 dist
scripts/portal/smoke_test.sh       部署后冒烟
docs/portal-api.md          接口契约（权威）
```

## 3. 数据

- 新库 `wscf_portal`：`prison_area`、`staff`、`staff_area`、`inmate`、`device`、`message`、`verdict`、`slang`、`model_service`、`ingest_state`、`audit_log`。
- 关系：狱警 N─M 监区；监区 1─N 犯人；犯人 1─N 设备（设备 `node_id` 对齐采集节点）；犯人 1─N 消息；消息来自设备；`verdict` 是线索镜像。
- `ingest` 已切到 PG 源（`WSCF_INGEST_SOURCE=postgres`）：读 `core` 增量（`transcripts` / `clues` / `rules`）写 `public` 投影；游标存 `public.ingest_state`。SQLite 已归档，仅作回滚材料。
- 演示数据：`app/portal/sql/seed.sql`（监区/狱警/犯人/设备/6 个模型元数据）；`python -m app.portal.dev_seed` 可插入约 30 条演示消息用于页面验收（重复执行幂等）。
- 中心机 2026-12-02 上线时已执行一次 dev_seed（30 条演示消息 + 5 条判断）；ingest 同时回填了 SQLite 里的真实历史转写/线索，后续新音频会自动追加。清空演示数据：`TRUNCATE message, verdict RESTART IDENTITY CASCADE;` 后重启 ingest 会重新回填真实数据。

### 3.1 设备与犯人（v2，2026-12-02）

- 设备统一为**拾音终端**（`type=microphone`），一台设备 ↔ 一名犯人（数据库部分唯一索引强制 1:1）。
- 每台设备有固定 `ip_address`；新增设备/修改 IP 时后端自动令 `node_id = ip_address`（现场节点以 IP 作为音频包标识）；
  DV-001~003 保留历史 `node_id`（`cell-07-bed-01` 等），ingest 同时按 `node_id` 与 `ip_address` 解析设备。
- 设备、犯人、监区、狱警全部支持新增/编辑/删除；删除为**软删**（`deleted_at`），历史消息不丢，编号/IP 在软删后可复用。
- 写操作仅 `root` / `leader`，全部记 `audit_log`；删除监区有引用返回 409 `E_AREA_IN_USE`，
  删除仍绑设备的犯人返回 409 `E_INMATE_HAS_DEVICE`；设备↔犯人绑定冲突返回 409 `E_BINDING_CONFLICT`。
- 大屏设备在线状态：该设备最近 10 分钟有消息 → 在线，否则离线（ingest 按 `message.device_id` 统计）。

### 3.2 模型上线页交互（v2）

- 打开时 6 张模型卡固定「未上线」（红色），**不做自动探测/轮询**。
- 单卡「上线」→ 检测中动画（≥1.2 秒）→ 调 `/api/models/status?force=1`（跳过 3 秒缓存）→ 服务在跑显示「已上线」绿，
  否则「上线失败」红 + 原因，可重新上线。
- 「一键上线」按顺序逐卡检测；顶部汇总「已上线 n / 6」；检测前统计区显示「待检测」。

![模型默认未上线](screenshots/portal-models-default.png)

![设备管理](screenshots/portal-devices.png)

### 3.2.1 音频回听（P4，2026-12-06）

- 大屏线索卡 ▶ 调 `GET /api/clues/{id}/audio`：portal 用 `WSCF_EDGE_API`（默认 127.0.0.1:8765）代理边缘
  `GET /v1/clips/<clip_ref>`，成功后回写 `public.audit_log`（action=audio.play，screen 模式 actor=screen）。
- 鉴权：边缘要求 `X-Edge-Token` 与 `WSCF_EDGE_CLIP_TOKEN` 一致（未配置时退回 allow_cidrs 白名单）；
  portal 进程需配置同一个 token。
- clip_ref：优先 `core.clues.audio_ref`，为空用 `event_ids[0] → core.events.clip_ref` 兜底；缓存保留 7 天，
  过期/缺失返回 404（E_AUDIO_NOT_FOUND / E_AUDIO_EXPIRED），前端 toast 提示。

## 3.3 使用与呈现（判级 v3，已实现 2026-12-06）

判级 v3 后端已实现并部署 .142：`grading.mode` 默认 `per_utterance`（旧逻辑），`context` 为可选的快慢路径上下文判级；回滚改回 `per_utterance` 并重启 wscf-api 即可。规则与权重权威见 [grading-model.md](grading-model.md)。

| 区域 | 呈现 | 说明 |
|---|---|---|
| 实时消息（左栏） | 转写 + 情绪徽标 + 声学 chips（尖叫/撞击等），**不显示 L1/L2/L3** | 快路径，不等 LLM |
| 线索卡（右栏） | 等级 / 风险方向 / 人·监室·时间 / 状态 / 依据 / 上下文展开 / 播放 / 定位 / 已复核 | 慢路径，约 10~30 秒 |
| 交互 | 点线索卡 → 左栏定位并高亮对应句子；播放音频（边缘保留 7 天）；标记已复核 | 播放写 audit_log（见 §3.2.1） |
| 筛选 | 状态（全部/待复核/已复核）/ 等级 / 监室 / **仅新线索(v3)** | 默认全部；`only_new=1` 只返回 `grade_status` 非空的新规则线索，历史线索（grade_status 为空）勾选后不显示 |
| 「演示案例」页（后台，P5） | 种子案例卡，标「案例回放」+ 场景时间；点开看依据与上下文 | 读 `core.clues` 中 `demo=1` 的案例；演示用案例回放，不改系统时间 |
| 「黑话规则」页（后台，P5） | 只读展示 `config/slang_terms.json`：词/别名/ASR 变体、月份/节日/时段/监室、同现与排除词、来源 | 只读，供评审/值班查阅 |

### 3.3.1 接口与配置（P3/P4/P5）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/clues` | 查询参数 `status=pending\|reviewed\|closed\|all`、`level=1\|2\|3`、`room`、`only_new=1`、`limit`；`only_new=1` 见上表 |
| GET | `/api/clues/{id}` | 线索详情：等级/风险方向/依据/上下文/证据/音频可用性/复核状态 |
| POST | `/api/clues/{id}/review` | 标记已复核：screen 模式免登录（actor=screen），admin 模式需 JWT；写 `audit_log` |
| GET | `/api/clues/{id}/audio` | 代理边缘 `GET /v1/clips/<clip_ref>` 回放；audit_log `action=audio.play`（actor=screen 或 police_id）；404 不存在/过期、410 超 7 天 |
| GET | `/api/screen/state` | 大屏状态：新增顶层 `clues`（待复核 30 条）与 `messages[].clue_id` / `acoustic_tags` |
| GET | `/api/demo/cases` | P5：`core.clues demo=1` 的演示案例列表（种子数据，UI 标「案例回放」） |
| GET | `/api/rules/slang` | P5：只读 `config/slang_terms.json`（当前 4 条样例） |

env（详见 §3.2.1 与 [deployment.md](deployment.md) §8）：

| 变量 | 位置 | 说明 |
|---|---|---|
| `WSCF_EDGE_API` | portal `config/portal.env` | 边缘 API 基址，音频代理默认 `http://127.0.0.1:8765` |
| `WSCF_EDGE_CLIP_TOKEN` | 边缘与 portal 配同一值（env，不入库） | 边缘未配置时退回 `ingest.allow_cidrs` 白名单；portal 用 `X-Edge-Token` 透传 |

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

## 5. 运维

```bash
systemctl status wscf-portal-admin wscf-portal-screen wscf-portal-ingest
journalctl -u wscf-portal-admin -f            # 或 tail -f ~/wscf/logs/portal-admin.log
journalctl -u wscf-portal-ingest -f
curl -s http://127.0.0.1:8501/api/health
curl -s http://127.0.0.1:8502/api/screen/state | head -c 500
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
| 8501 打不开 | `ss -lnt | grep 8501`；看 portal-admin 日志；确认 wscf-console 已停用 |
| 大屏无消息 | `systemctl status wscf-portal-ingest`；查 PG `message` 行数；确认 `WSCF_INGEST_SOURCE=postgres`、`ingest_state` 游标是否已到最新 |
| 模型页全部离线 | 判断机 `curl 192.168.1.142:8080/v1/health`；边缘 `curl 127.0.0.1:8765/health`；检查 `config/portal.env` 的 URL |
| 登录失败 | 账号在 PG `core.users`（900001/123456 等，`WSCF_PORTAL_ACCOUNT_SOURCE=auto`）；本地 dev 用 `WSCF_PORTAL_DEV=1` 回退账号 |
| PG 连不上 | `systemctl status postgresql`；`pg_isready -h 127.0.0.1 -p 5432`；DSN 在 `config/portal.env`（勿提交 git） |

## 6. 验收清单

- [ ] `http://192.168.1.156:8501` 登录（900001/123456）→ 模型上线页 6 个模型状态正确
- [ ] 管理页 4 个子页可打开：狱警→监区→犯人→设备逐级可见；监区详情含犯人+设备；犯人详情含关联监区+设备；设备可改绑
- [ ] `http://192.168.1.156:8502` 三栏大屏：左栏实时消息（转写+情绪+声学 chips，无等级）、右栏线索卡（等级/风险方向/依据/上下文/状态）、点线索定位左栏、筛选（状态/等级/监室/仅新线索 v3）、右栏时钟秒级
- [ ] 线索回听：点 ▶ 可播放（边缘 7 天内）；过期/缺失 toast 区分；`public.audit_log` 有 `audio.play` 记录
- [ ] 后台 8501 新增「演示案例」「黑话规则」两页可打开；演示案例标「案例回放」，规则页只读
- [ ] 三个板块全屏/画中画可用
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
| 登录 | 沿用中心账号 900001/123456（SQLite users + 同一 JWT 密钥） |

回滚：见 §5「回滚到旧 Streamlit 看板」。

### v2（2026-12-02 下午，提交 5cb0947）

| 项 | 结果 |
|---|---|
| 设备/犯人 CRUD | 6 台拾音终端，固定 IP `192.168.1.101` ~ `192.168.1.106`，1:1 绑定 6 名犯人；新增/编辑/软删/绑定经中心机实测 |
| 模型页 | 打开默认 6 张全红「未上线」；点击「一键上线」6/6 变绿「全部上线」（center 6 模型 + edge 均健康，GPU 77%） |
| 真实音频链路 | 注入 6.4s WAV，`node_id=192.168.1.101`（IP 即节点标识）→ 边缘 KWS → 中心转写「救命啊，别打了…」→ L1「言语关键词」→ 大屏出现并映射到张某某（DV-001），设备状态在线 |
| 数据 | 演示/测试的 message/verdict 已清空（0 条），基础数据保留可编辑；同步游标保留，不回放旧数据 |
| 迁移 | 中心库已应用 `app/portal/sql/schema.sql` + `migrate_v2.sql` + `migrate_v3.sql`（可重复执行；portal 启动也会自动补 emotion_detail 列） |
