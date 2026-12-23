# 前端交接文档（2026-12-08，8501/8502 重构与 SSE 已上线）

状态：8501 后台四模块 / 8502 大屏（监室树 + 解释面板 + SSE）已上线｜面向：前端接手人｜配套：[portal.md](portal.md) · [portal-api.md](portal-api.md) · [grading-model.md](grading-model.md)

---

## 0. 五分钟上手

| 前端 | 开发机网关（.177） | 直连后端（.156） | 登录 |
|---|---|---|---|
| 管理后台 admin（8501） | http://192.168.1.177:8511 | http://192.168.1.156:8501 | 900001 / 123456 |
| 大屏 screen（8502） | http://192.168.1.177:8512 | http://192.168.1.156:8502 | 免登录 |
| 实时监控 live | http://192.168.1.177:8513 | —（生产未部署 8503 服务，仅作 admin 构建中的 monitor.html） | 免登录 |

- 代码全在 web/（pnpm monorepo）；构建产物本地在 .deploy/web-dist/{admin,screen,live}，线上在 .156:/home/wscf/wscf/web-dist/{admin,screen,live}。
- 新中心 .147（Kylin V10 + PostgreSQL 18.7）已部署同一套 web-dist 并起了 portal 8501/8502；无 GPU、wscf-api 未运行、未接生产流量，仅供迁移验证。
- 起网关：bash scripts/web/start-gateway.sh；状态/停止：--status / --stop；自启：bash scripts/web/install-gateway-service.sh（systemd --user，需真实桌面会话）。
- 网关只是“静态托管 + /api 反代”；也可直接访问 .156 的 8501/8502，不依赖开发机。

### 静态地址（都是写死的，改哪里）

| 位置 | 值 | 改法 |
|---|---|---|
| 网关反代目标 | 192.168.1.156:8501/8502 | scripts/web/dev-gateway.mjs 的 CENTER_HOST，或启动时环境变量 |
| portal 音频代理 | http://127.0.0.1:8765 | .156 的 config/portal.env：WSCF_EDGE_API |
| 音频 token | WSCF_EDGE_CLIP_TOKEN | 边缘 /home/wscf/.config/wscf/edge.env 与 portal 的 config/portal.env 必须一致 |
| 大屏/后台 API | 同源 /api（无 CORS） | 网关反代或 FastAPI 同源托管，无需配 baseURL |

---

## 1. 技术栈

React 18.3 + TypeScript 5.7 + Vite 6 + pnpm workspace；后台 Ant Design 5.22 + TanStack Query + react-router；大屏纯手写 CSS；shared 包放类型/常量/fetch 封装。

---

## 2. 代码地图（重点看这些）

前端：

```text
web/
├── apps/admin/src/
│   ├── components/AppLayout.tsx       # 侧边栏（8501 四模块）
│   ├── pages/ModelsPage.tsx           # 模型上线（默认路由 /models）
│   ├── pages/VoiceBaselinePage.tsx    # 声线基准（/voice）
│   ├── pages/SlangInjectPage.tsx      # 黑话注入（/slang）
│   ├── pages/StaffListPage.tsx 等     # 管理：狱警/监区/犯人/设备
│   ├── lib/portal.ts                  # 通用 API 封装（登录/模型/管理列表）
│   ├── lib/voiceApi.ts                # 声线基准/基线录制
│   ├── lib/slangApi.ts                # 黑话注入 CRUD
│   ├── lib/manageApi.ts               # 狱警/监区/监室/犯人/设备写操作
│   └── MonitorApp.tsx                 # live 监控入口（admin 的 monitor.html）
├── apps/screen/src/
│   ├── App.tsx                        # 左树 + 中消息 + 右线索 + 底部解释
│   ├── components/LeftTree.tsx        # 监区→监室→犯人树
│   ├── components/MessageColumn.tsx   # 中栏：无等级，只转写+情绪+声学 chips
│   ├── components/RightColumn.tsx     # 右栏：筛选条 + 线索卡（等级/依据/上下文/复核/播放）
│   ├── components/ExplanationPanel.tsx# 底部解释面板（7B/4B/一致性/原文引用/因子占比）
│   ├── components/ClueFilterBar.tsx   # 监区/监室/犯人/状态/等级/仅新线索
│   ├── hooks/useScreenFeed.ts         # /api/screen/stream（SSE）+ state 轮询兜底
│   ├── hooks/useClues.ts              # /api/clues 轮询（可见 4s / 隐藏 12s）
│   ├── hooks/useClueRelated.ts        # /api/clues/{id}/related（解释面板数据源）
│   ├── lib/sse.ts                     # EventSource 封装：重连/退避/Last-Event-ID
│   ├── lib/related.ts                 # 解释数据归一 + 7B/4B/原文引用解析
│   ├── lib/screenTree.ts              # 树选择 → 过滤参数/犯人集合
│   ├── lib/clues.ts                   # 线索类型/归一化
│   └── lib/audio.ts                   # 音频 URL 与错误文案
└── packages/shared/src/               # 公共类型/常量（level/emotion 等）
```

后端 portal（联调/定位 500 时看）：

```text
app/portal/
├── main.py                 # create_app：/api 路由 + SPA 托管（WSCF_PORTAL_MODE=admin|screen）
├── api/screen.py           # /api/screen/state（含 area/cell 过滤）、/api/screen/stream（SSE 代理）、/read
├── api/tree.py             # /api/cells CRUD + /api/tree（监区→监室→犯人）
├── api/clues.py            # /api/clues 列表（含 area/cell/inmate 过滤）、详情、复核、音频代理
├── api/clues_related.py    # /api/clues/{id}/related（解释面板：factors/messages/context_refs）
├── api/rules.py            # /api/rules/slang 读 + CRUD（写仅 root）
├── api/{staff,areas,inmates,devices}.py  # 管理端资源
├── api/{models,health,auth,emotion_live}.py
└── sql/schema.sql          # 建表 DDL（含 public.cell 与 inmate.cell_id）
```

---

## 3. 三个应用

| 应用 | 端口 | 功能 |
|---|---|---|
| admin | 8501（网关 8511） | 后台四模块：模型上线（默认）/ 声线基准 / 黑话注入 / 管理（狱警·监区·监室·犯人·设备） |
| screen | 8502（网关 8512） | 免登录大屏：左监区→监室→犯人树，中实时消息（无等级），右线索卡/筛选，底部解释面板（7B/4B 结论） |
| live | 8513 | admin 的 monitor.html 独立入口（同一份构建，根路径即监控页） |

---

## 4. 前后端交互（SSE 已接，数据仍走 HTTP）

### 4.1 大屏实时刷新：SSE 变更通知 + HTTP 拉数据

| 通道 | 接口 | 说明 |
|---|---|---|
| 变更通知 | GET /api/screen/stream | SSE（text/event-stream）。portal 代理中心 WSCF_CENTER_API 的 /v1/stream，上游命名事件统一改写为 screen.changed；事件体不解析，只触发一次 state 拉取 |
| 数据快照 | GET /api/screen/state | messages/inmates/verdicts/stats/clues；带 ETag，未变化 304 |
| 右栏线索 | GET /api/clues?status=&level=&room=&area_id=&cell_id=&inmate_id=&limit=50&only_new=1 | 可见 4s，隐藏 12s |
| 解释面板 | GET /api/clues/{id}/related | 选中线索时拉一次；factors/messages/context_refs/audio_url |
| 左栏树 | GET /api/tree | 30s 轮询；点监区/监室/犯人后过滤 state 与 clues |
| 复核 | POST /api/clues/{id}/review | 点击时 |
| 音频 | GET /api/clues/{id}/audio | 点击播放时 |

SSE 行为约定（前端已实现，见 lib/sse.ts / hooks/useScreenFeed.ts）：

- 浏览器只连同源 `/api/screen/stream`，不直连 .142（避开 CORS/网络限制）；portal 负责转发。
- 收到任意一条 `screen.changed` 只做一件事：合并 120ms 内的连续事件后重拉一次 `/api/screen/state`（带 ETag）。
- 在线时仍有 15s 安全网轮询，防极端丢事件；SSE 失败/断线回退 1s 轮询。
- 页面隐藏时关闭 EventSource，轮询降到 5s；恢复可见立即重连并刷新。
- 断线重连由 EventSource 自动进行，portal 支持 Last-Event-ID（请求头优先，?`last_event_id=` 兜底）。
- 上游不可用：portal 返回 `event: screen.error`（随后结束连接）或 503 `E_CENTER_UNAVAILABLE`，前端自动回退轮询。

> 实时刷新默认由 SSE 变更通知驱动；HTTP 轮询只作断线兜底。

### 4.2 接口速查

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/screen/stream | SSE 变更通知；事件名统一 `screen.changed`，错误事件 `screen.error` |
| GET | /api/screen/state | 大屏快照；参数 inmate_id/area_id/cell_id/limit；messages 含 clue_id/acoustic_tags |
| POST | /api/screen/read | {"inmate_id":"P-001"} 标记该犯人消息已读 |
| GET | /api/tree | 监区→监室→犯人树（免登录） |
| GET/POST/PUT/DELETE | /api/cells | 监室 CRUD；读免登录，写 root/leader；有犯人 409 E_CELL_NOT_EMPTY |
| GET | /api/clues | 参数 status/level/room/area_id/cell_id/inmate_id/limit/only_new；返回 evidence/context_refs/night/rule_version |
| GET | /api/clues/{id} | 线索详情 + 关联 message |
| GET | /api/clues/{id}/related | 解释面板：factors/messages/context_refs/audio_url；证据含 7B/4B/原文引用 |
| POST | /api/clues/{id}/review | {status:"reviewed"/"closed", note?}；screen 免登录 actor=screen；admin 需 JWT |
| GET | /api/clues/{id}/audio | 音频代理（audio/wav；404 过期/不存在，502 边缘不可用） |
| GET | /api/rules/slang | 黑话语料（admin JWT） |
| POST/PUT/DELETE | /api/rules/slang[/{id}] | 黑话注入 CRUD（写仅 root；原子写 + 备份 + 审计） |
| POST | /api/auth/login | 警号+密码换 JWT（admin） |
| GET | /api/health | 就绪检查 |

### 4.3 解释面板与 7B/4B 结论

底部 ExplanationPanel 只在选中线索后出现，数据全部来自 `GET /api/clues/{id}/related`：

- **factors**：判级因子（factor/label/weight/detail）。后端把核心证据与 `context_trace` 展平成因子，前端按 weight 换算占比条形图。
- **messages**：只含“导致该等级”的触发句/证据句（role=trigger|evidence），逐条可播放；上下文句不在其中。
- **context_refs**：前/当前/后句，仅展示，不进相关消息。
- **audio_url**：统一 `/api/clues/{id}/audio`，逐条播放先用同一片段。
- **7B/4B 结论**：证据 proposition 形如 `7B=实时风险；4B=转述；原文引用：「他说再过来就捅死他」`。7B 是精度门（高精度优先），4B 负责召回；两模型结论不一致时面板提示人工复核。原文引用由后端做原文校验，引不出时写“无可用原文引用”。
- 解析失败/旧线索没有双模型证据时降级显示“未包含双模型结论”，不阻塞线索卡；前端解析见 lib/related.ts。

### 4.4 监室树

- 数据：`GET /api/tree` 返回 `[{area_id,code,name,cells:[{cell_id,name,status,inmates:[{inmate_id,inmate_no,name,status,risk_level}]}]}]`；只含未删除数据，未分配监室的犯人不进树。
- 交互：点监区/监室/犯人后，state 与 clues 请求自动带 `area_id/cell_id/inmate_id`；点犯人时中栏只看该犯人并上报已读。
- 数据来源：管理后台「管理 → 监区」内含监室 CRUD；`inmate.cell_id` 关联监室，`inmate.room` 文本保留兼容旧数据。

### 4.5 黑话注入

- 页面：后台 `/slang`（侧边栏「黑话注入」），表格列为 黑话 / 解释 / 类别 / 严重度 / 来源 / 操作。
- 接口：`GET/POST/PUT/DELETE /api/rules/slang`；写操作仅 root，非法/空 term 400，重名 409 `E_DUPLICATE_TERM`。
- 落盘：`config/slang_terms.json`（原子写 + 写前备份 `.bak` + `audit_log(action=rules.slang.*)`）；.156 写入后由 `wscf-slang-sync.timer` 同步到 .142。
- 口径：**只做展示注释、0 分，不参与判级**；判级硬信号仍只有 4 条，见 [grading-model.md](grading-model.md)。

### 4.6 关键字段（core.clues）

context_refs（前/当前/后句）、grade_status（待复核/已复核/关闭）、audio_ref、session_id；列表额外返回 night/time_label/rule_version（v3/legacy）。旧规则线索 grade_status 为空，默认被 only_new=1 隐藏。

### 4.7 鉴权

- admin：JWT（Bearer），前端统一 401 跳登录；
- screen：免登录；复核/播放审计 actor=screen（后端固定）；
- 音频 token：portal 与边缘共享 WSCF_EDGE_CLIP_TOKEN，浏览器不接触 token；
- 写接口（狱警/监区/监室/犯人/设备/黑话）要求 root/leader；黑话写仅 root。

---

## 5. 本地开发

```bash
cd web
pnpm install
pnpm dev:admin     # 5173，/api 代理默认 192.168.1.156:8501（见 vite.config.ts）
pnpm dev:screen    # 5174，/api 代理默认 127.0.0.1:9000
```

联调建议：直接改代理到 http://192.168.1.156:8501（admin）/8502（screen），或起开发机网关：
bash scripts/web/start-gateway.sh（静态用 .deploy/web-dist，API 反代 .156）。

---

## 6. 构建与部署（两套目标）

```bash
# 1) 构建全部前端（admin+screen+live），产出 .deploy/web-dist 与 web-dist.tar.gz
bash scripts/portal/package_web.sh

# 2) 部署到 .156（portal 同源托管）
scp .deploy/web-dist.tar.gz wscf@192.168.1.156:/home/wscf/
ssh wscf@192.168.1.156 'cd /home/wscf/wscf && rm -rf web-dist && tar xzf /home/wscf/web-dist.tar.gz'
sudo systemctl restart wscf-portal-admin wscf-portal-screen
```

- 开发机网关不重启也能读到新文件（静态每次请求读盘），但换了 hash 资源建议刷新页面；
- live = admin 构建产物里 monitor.html 复制为 live/index.html（见 package_web.sh）；
- 只改大屏时可用：pnpm --filter @wscf/screen build，把 web/apps/screen/dist 覆盖到 web-dist/screen；
- 新中心 .147 的部署路径为 /opt/wscf/wscf/web-dist，单元同为 wscf-portal-admin / wscf-portal-screen；当前仅 portal 起、未接生产流量。

---

## 7. 常见坑

| 现象 | 原因/处理 |
|---|---|
| 页面还是旧版 | 网关/portal 静态目录没更新，或浏览器缓存；强刷并确认 web-dist 文件时间 |
| 大屏不秒级刷新 | 先看浏览器 Network 里 /api/screen/stream 是否 200 + text/event-stream；中心不可达时会回退 1s 轮询（功能仍可用） |
| SSE 连上又断 | 中心 /v1/stream 心跳/超时或 WSCF_CENTER_API 配置错；portal 日志有“中心 SSE 不可用/连接异常” |
| 右侧一直空 | 默认「仅新线索(v3)」开着，而还没有 v3 新线索；关掉开关看历史，或等新事件 |
| 解释面板空白/降级 | 线索无 evidence 或旧规则线索；related 仍应返回 clue/messages，面板显示降级提示 |
| 播放 404 | 边缘缓存只保留 7 天；过期正常，前端 toast 提示 |
| 播放 502 | 边缘不可达或 token 不一致（检查两侧 WSCF_EDGE_CLIP_TOKEN） |
| 复核 401 | 跑在 admin 模式（需 JWT）；大屏应跑 screen 模式 |
| 写接口 403 | 当前账号非 root/leader（黑话写仅 root） |
| 网关 --stop 无效 | 确认脚本新版（按进程名+端口双清理）；端口仍被占时 pgrep -af dev-gateway |
| 接口 500 | 看 journalctl -u wscf-portal-screen/admin 与 journalctl -u wscf-api |

---

## 8. 最近改动（2026-12-08）

- 8501 后台重构为四模块：模型上线（默认）/ 声线基准 / 黑话注入 / 管理（狱警·监区·监室·犯人·设备）；
- 8502 大屏重构为三栏 + 底部解释面板：左监室树、中实时消息（无等级）、右线索卡/筛选；
- 新增 `GET /api/tree`、`/api/cells` CRUD、`inmate.cell_id`；监室数据从 `inmate.area_id+room` 幂等回填；
- 新增 `GET /api/clues/{id}/related`：解释因子、触发/证据消息、上下文、逐条播放；双模型 7B/4B 结论与原文引用；
- 新增 `GET /api/screen/stream`：portal 代理中心 `/v1/stream`，事件统一 `screen.changed`，大屏默认 SSE + 轮询兜底；
- `/api/clues` 与 `/api/screen/state` 支持 area_id/cell_id/inmate_id 范围过滤；
- 黑话注入 CRUD 上线（仅 root 写；注释 0 分，不参与判级）；
- 判级 v3 以 `grading.mode=context` 运行：慢路径线索约 10~30s 后出现，带上下文/证据/双模型结论。

---

## 9. 交接清单

- [ ] 能起网关并访问 8511/8512；能直接访问 .156:8501/8502
- [ ] 知道构建命令与两个部署目标（.deploy/web-dist、.156:web-dist）
- [ ] 知道大屏默认走 SSE（/api/screen/stream），断线才回退轮询
- [ ] 知道 8501 四模块入口与 8502 三栏 + 解释面板布局
- [ ] 知道监室树过滤参数（area_id/cell_id/inmate_id）与 `/api/tree`
- [ ] 知道解释面板 7B/4B 结论来自 `/api/clues/{id}/related` 的 factors.detail
- [ ] 知道黑话注入只做注释、0 分，写操作仅 root
- [ ] 知道 token/IP 静态位置（网关 CENTER_HOST、portal.env、edge.env）
- [ ] 知道 only_new / 旧规则 / 音频 7 天限制
- [ ] 会看 portal/api 与 wscf-api 日志定位 500/401/502
- [ ] 知道 .147 是迁移验证环境（portal 8501/8502 已起，未接生产流量）

## 附录：回滚

- 前端：保留旧 web-dist.tar.gz，解包覆盖 + 重启 portal 即可；
- 判级：.142 配置 grading.mode 改回 per_utterance 重启 wscf-api；
- 全量存档：git tag pre-grading-v3-2026-12-06 / .156:/home/wscf/backup/archive-pre-grading-v3.tgz。
