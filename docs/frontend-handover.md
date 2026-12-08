# 前端交接文档（2026-12-06，判级 v3 已上线）

状态：P3/P4/P5 已完成并部署｜面向：前端接手人｜配套：[portal.md](portal.md) · [portal-api.md](portal-api.md) · [grading-model.md](grading-model.md)

---

## 0. 五分钟上手

| 前端 | 开发机网关（.177） | 直连后端（.156） | 登录 |
|---|---|---|---|
| 管理后台 admin | http://192.168.1.177:8511 | http://192.168.1.156:8501 | 900001 / 123456 |
| 大屏 screen | http://192.168.1.177:8512 | http://192.168.1.156:8502 | 免登录 |
| 实时监控 live | http://192.168.1.177:8513 | —（.156 未部署 8503） | 免登录 |

- 代码全在 web/（pnpm monorepo）；构建产物本地在 .deploy/web-dist/{admin,screen,live}，线上在 .156:/home/wscf/wscf/web-dist/{admin,screen}。
- 起网关：bash scripts/web/start-gateway.sh；状态/停止：--status / --stop；自启：bash scripts/web/install-gateway-service.sh（systemd --user，需真实桌面会话）。
- 网关只是"静态托管 + /api 反代"；也可直接访问 .156 的 8501/8502，不依赖开发机。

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

~~~text
web/
├── apps/admin/src/
│   ├── App.tsx                    # 路由（/demo/cases、/rules/slang 为 P5 新增）
│   ├── components/AppLayout.tsx   # 侧边栏（P5 新增两项）
│   ├── pages/DemoCasesPage.tsx    # 演示案例（案例回放，只读）
│   ├── pages/SlangRulesPage.tsx   # 黑话规则（只读语料条件表）
│   ├── lib/portal.ts              # API 封装（fetchDemoCases/fetchSlangRules 等）
│   └── MonitorApp.tsx             # live 监控入口（admin 的 monitor.html）
├── apps/screen/src/
│   ├── App.tsx                    # 两栏：左实时消息 / 右三级判断；筛选状态
│   ├── components/MessageColumn.tsx   # 左栏：无等级，只转写+情绪+声学 chips
│   ├── components/RightColumn.tsx     # 右栏：线索卡（等级/依据/上下文/复核/播放）
│   ├── components/ClueFilterBar.tsx   # 状态/等级/监室/仅新线索
│   ├── hooks/useScreenFeed.ts     # /api/screen/state 轮询（可见 1s / 隐藏 5s）
│   ├── hooks/useClues.ts          # /api/clues 轮询（可见 4s / 隐藏 12s）
│   ├── lib/clues.ts               # 线索类型/归一化
│   └── lib/audio.ts               # 音频 URL 与错误文案
└── packages/shared/src/           # 公共类型/常量（level/emotion 等）
~~~

---

## 3. 三个应用

| 应用 | 端口 | 功能 |
|---|---|---|
| admin | 8501（网关 8511） | 登录；模型/狱警/监区/犯人/设备管理；演示案例；黑话规则；线索复核 |
| screen | 8502（网关 8512） | 免登录大屏：左实时消息（无等级）+ 右三级判断线索卡；筛选/定位/复核/音频回听 |
| live | 8513 | admin 的 monitor.html 独立入口（同一份构建，根路径即监控页） |

---

## 4. 前后端交互（重点：不是 WebSocket）

### 4.1 大屏当前是 HTTP 轮询

| 数据 | 接口 | 间隔 |
|---|---|---|
| 犯人/消息/统计/快照 | GET /api/screen/state | 可见 1s，隐藏 5s |
| 右栏线索 | GET /api/clues?status=&level=&room=&limit=50&only_new=1 | 可见 4s，隐藏 12s |
| 复核 | POST /api/clues/{id}/review | 点击时 |
| 音频 | GET /api/clues/{id}/audio | 点击播放时 |

> 没有用到 WebSocket 或 SSE。中心 API 另有 GET /v1/stream（SSE：system.status/clue.created/alarm.triggered）与移动端 WebSocket 推送，大屏目前没接；若以后要"红闪/声音告警秒级到达"，把 useScreenFeed 换成 EventSource 即可（后端已支持）。

### 4.2 接口速查

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/screen/state | 大屏快照：inmates/messages/verdicts/stats/clues；messages 含 clue_id/acoustic_tags |
| GET | /api/clues | 线索列表；参数 status/level/room/limit/only_new；返回 evidence/context_refs/night/rule_version |
| GET | /api/clues/{id} | 线索详情 + 关联 message |
| POST | /api/clues/{id}/review | {status:"reviewed"|"closed", note?}；screen 免登录 actor=screen；admin 需 JWT |
| GET | /api/clues/{id}/audio | 音频代理（audio/wav；404 过期/不存在，502 边缘不可用） |
| GET | /api/demo/cases | 演示案例（demo=1，admin JWT） |
| GET | /api/rules/slang | 黑话语料只读（admin JWT；每次请求实时读文件） |
| POST | /api/auth/login | 警号+密码换 JWT（admin） |
| GET | /api/health | 就绪检查 |

### 4.3 关键字段（core.clues）

context_refs（前/当前/后句）、grade_status（待复核/已复核/关闭）、audio_ref、session_id、demo；列表额外返回 night/time_label/rule_version（v3/legacy）。旧规则线索 grade_status 为空，默认被 only_new=1 隐藏。

### 4.4 鉴权

- admin：JWT（Bearer），前端统一 401 跳登录；
- screen：免登录；复核/播放审计 actor=screen（后端固定）；
- 音频 token：portal 与边缘共享 WSCF_EDGE_CLIP_TOKEN，浏览器不接触 token。

---

## 5. 本地开发

~~~bash
cd web
pnpm install
pnpm dev:admin     # 5173，/api 代理默认 127.0.0.1:9000（改 vite.config.ts 或起本地 portal）
pnpm dev:screen    # 5174
~~~

联调建议：直接改代理到 http://192.168.1.156:8501（admin）/8502（screen），或起开发机网关：
bash scripts/web/start-gateway.sh（静态用 .deploy/web-dist，API 反代 .156）。

---

## 6. 构建与部署（两套目标）

~~~bash
# 1) 构建全部前端（admin+screen+live），产出 .deploy/web-dist 与 web-dist.tar.gz
bash scripts/portal/package_web.sh

# 2) 部署到 .156（portal 同源托管）
scp .deploy/web-dist.tar.gz wscf@192.168.1.156:/home/wscf/
ssh wscf@192.168.1.156 'cd /home/wscf/wscf && rm -rf web-dist && tar xzf /home/wscf/web-dist.tar.gz'
sudo systemctl restart wscf-portal-admin wscf-portal-screen
~~~

- 开发机网关不重启也能读到新文件（静态每次请求读盘），但换了 hash 资源建议刷新页面；
- live = admin 构建产物里 monitor.html 复制为 live/index.html（见 package_web.sh）；
- 只改大屏时可用：pnpm --filter @wscf/screen build，把 web/apps/screen/dist 覆盖到 web-dist/screen。

---

## 7. 常见坑

| 现象 | 原因/处理 |
|---|---|
| 页面还是旧版 | 网关/portal 静态目录没更新，或浏览器缓存；强刷并确认 web-dist 文件时间 |
| 右侧一直空 | 默认「仅新线索(v3)」开着，而还没有 v3 新线索；关掉开关看历史，或等新事件 |
| 播放 404 | 边缘缓存只保留 7 天；过期正常，前端 toast 提示 |
| 播放 502 | 边缘不可达或 token 不一致（检查两侧 WSCF_EDGE_CLIP_TOKEN） |
| 复核 401 | 跑在 admin 模式（需 JWT）；大屏应跑 screen 模式 |
| 网关 --stop 无效 | 确认脚本新版（按进程名+端口双清理）；端口仍被占时 pgrep -af dev-gateway |
| 接口 500 | 看 journalctl -u wscf-portal-screen/admin 与 journalctl -u wscf-api |

---

## 8. 最近改动（2026-12-06）

- P3 大屏：左栏无等级；右栏线索卡/筛选/点击定位/复核；only_new；
- P4 音频：边缘 /v1/clips + portal 代理 + 审计 + 7 天；
- P5 后台：「演示案例」「黑话规则」两页 + 种子案例 5 条；
- 判级 v3 后端上线（grading.mode=context）：慢路径线索 ~60s 后出现，带上下文/证据；
- 慢路径线索已接告警总线（SSE 可用但大屏仍轮询）。

---

## 9. 交接清单

- [ ] 能起网关并访问 8511/8512；能直接访问 .156:8501/8502
- [ ] 知道构建命令与两个部署目标（.deploy/web-dist、.156:web-dist）
- [ ] 知道大屏是轮询不是 WS；知道 SSE /v1/stream 未接
- [ ] 知道 token/IP 静态位置（网关 CENTER_HOST、portal.env、edge.env）
- [ ] 知道 only_new / 旧规则 / 音频 7 天限制
- [ ] 会看 portal/api 与 wscf-api 日志定位 500/401/502

## 附录：回滚

- 前端：保留旧 web-dist.tar.gz，解包覆盖 + 重启 portal 即可；
- 判级：.142 配置 grading.mode 改回 per_utterance 重启 wscf-api；
- 全量存档：git tag pre-grading-v3-2026-12-06 / .156:/home/wscf/backup/archive-pre-grading-v3.tgz。
