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
                    └─▶ SQLite 过渡写库（ingest 同步来源，P4 移除）
```

| 服务 | 端口 | 单位 | 说明 |
|---|---|---|---|
| wscf-portal-admin | 8501 | `deploy/wscf-portal-admin.service` | FastAPI + admin SPA |
| wscf-portal-screen | 8502 | `deploy/wscf-portal-screen.service` | FastAPI + screen SPA |
| wscf-portal-ingest | - | `deploy/wscf-portal-ingest.service` | SQLite（过渡）→ PostgreSQL 同步 worker；P3 后改读 core |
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
  api/                      health/auth/models/staff/areas/inmates/devices/screen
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
- 流水线过渡期的 SQLite 写库由 `ingest` **只读**增量同步（`transcripts` / `clues` / `rules` → PG）。游标存 `ingest_state`；P4 移除 SQLite 后改读 PG `core` schema。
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
| 大屏无消息 | `systemctl status wscf-portal-ingest`；查 PG `message` 行数；确认 `WSCF_SQLITE_PATH` 可读、`ingest_state` 游标是否已到最新 |
| 模型页全部离线 | 判断机 `curl 192.168.1.142:8080/v1/health`；边缘 `curl 127.0.0.1:8765/health`；检查 `config/portal.env` 的 URL |
| 登录失败 | 账号在 SQLite `users` 表（900001/123456 等），与 wscf-api 同源；本地 dev 用 `WSCF_PORTAL_DEV=1` 回退账号 |
| PG 连不上 | `systemctl status postgresql`；`pg_isready -h 127.0.0.1 -p 5432`；DSN 在 `config/portal.env`（勿提交 git） |

## 6. 验收清单

- [ ] `http://192.168.1.156:8501` 登录（900001/123456）→ 模型上线页 6 个模型状态正确
- [ ] 管理页 4 个子页可打开：狱警→监区→犯人→设备逐级可见；监区详情含犯人+设备；犯人详情含关联监区+设备；设备可改绑
- [ ] `http://192.168.1.156:8502` 三栏大屏：点击犯人切换消息、消息气泡计数、L1/L2/L3 配色、黑话下划线+玫红释义、右栏时钟秒级、三级判断倒序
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
