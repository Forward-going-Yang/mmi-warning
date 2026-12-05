# 前端交接文档（2026-12-04）

状态：**已迁移到开发机（8511/8512/8513），React 版本** | 面向：前端接手人
配套：[portal-api.md](portal-api.md) · [portal.md](portal.md) · [emotion-baseline-integration.md](emotion-baseline-integration.md)

---

## 0. 五分钟上手

| 前端 | 当前访问地址（开发机 192.168.1.177） | 直连后端（wscf-node 192.168.1.156） | 登录 |
|---|---|---|---|
| 管理后台 admin | **http://192.168.1.177:8511** | http://192.168.1.156:8501 | 需要（900001 / 123456） |
| 大屏 screen | **http://192.168.1.177:8512** | http://192.168.1.156:8502 | 免登录 |
| 实时监控 live | **http://192.168.1.177:8513** | —（8503 未部署） | 免登录 |

- 代码全在 **web/**（pnpm monorepo），构建产物在 **.deploy/web-dist/{admin,screen,live}**；
- 接口走**同源 /api**，开发机网关把 /api 反代到 **wscf-node(.156)** 的 8501/8502，**没有 CORS 问题**；
  - 2026-12-05 起 portal 与数据库已迁到 .156；.142 现在只跑 wscf-api + vLLM（判级/推理）。
- 起网关：bash scripts/web/start-gateway.sh（详见 §6，默认 CENTER_HOST=192.168.1.156）。
- **网关可选**：也可直接访问 http://192.168.1.156:8501（admin）/ :8502（screen），不依赖开发机。
- **网关自启**：bash scripts/web/install-gateway-service.sh（装成 systemd --user 服务，开机自启；需在真实桌面会话里执行）。

---

## 1. 技术栈（以及为什么是 React，不是 Vue）

| 项 | 版本/选型 |
|---|---|
| 框架 | **React 18.3** + TypeScript **5.7** |
| 构建 | **Vite 6**（构建命令含 tsc --noEmit，类型不过不产出） |
| 包管理 | **pnpm workspace**（web/pnpm-workspace.yaml） |
| 后台 UI | **Ant Design 5.22** + @ant-design/icons |
| 数据层 | **TanStack Query 5**（后台）+ 自研轮询 hook（大屏） |
| 路由 | react-router-dom 6 |
| 大屏样式 | **纯手写 CSS**（无 UI 库，深色大屏定制） |
| 共享层 | @wscf/shared：类型定义 + fetch 封装 + 常量 |

规模：**约 14600 行**（admin 10932 / screen 3234 / shared 474），9 个后台页面、11 个大屏组件。

> 结论：**不建议为了换 Vue 而重写**。理由与替代方案见 §10。

---

## 2. 目录结构（代码地图）

    web/
    ├── package.json                    根脚本：dev:admin / build / typecheck
    ├── pnpm-workspace.yaml             workspace 声明
    ├── apps/
    │   ├── admin/                      管理后台（8501 / 现 8511）
    │   │   ├── index.html              入口（挂 /src/main.tsx）
    │   │   ├── monitor.html            第二个入口（实时监控页，产物 live/）
    │   │   ├── vite.config.ts          dev 5173；/api 代理到 127.0.0.1:9000
    │   │   └── src/
    │   │       ├── main.tsx            应用挂载（index.html 用）
    │   │       ├── MonitorApp.tsx      应用挂载（monitor.html 用）
    │   │       ├── App.tsx             路由表 + RequireAuth + 布局
    │   │       ├── components/         通用组件（见下表）
    │   │       ├── pages/              9 个页面（见 §3.1）
    │   │       ├── hooks/useAreas.ts   监区下拉数据
    │   │       ├── lib/auth.ts         JWT/用户信息读写（localStorage）
    │   │       ├── lib/portal.ts       全部后台接口封装（约 900 行，最重要）
    │   │       ├── lib/labels.ts       枚举中文文案
    │   │       └── styles*.css         页面样式（按页拆文件）
    │   └── screen/                     大屏（8502 / 现 8512）
    │       ├── index.html
    │       ├── vite.config.ts          dev 5174；/api 代理到 127.0.0.1:9000
    │       └── src/
    │           ├── App.tsx             三栏布局 + 错误条 + 选中犯人状态
    │           ├── hooks/useScreenFeed.ts   轮询 /api/screen/state（可见 1s / 隐藏 5s）
    │           ├── hooks/useNow.ts      时钟
    │           ├── lib/emotion.ts       ★ 偏离/情绪解析与配色（含 >50% 显示规则）
    │           ├── lib/level.ts         1/2/3 级配色
    │           ├── lib/panelWindow.tsx  栏位全屏 / 画中画
    │           ├── components/          11 个组件（见 §3.2）
    │           └── styles.css           全部样式
    └── packages/shared/src/
        ├── api.ts                       request/get/post/put/del + ApiError（支持 baseUrl）
        ├── types.ts                     ★ 前后端契约类型（MessageItem/EmotionDetail/Device…）
        ├── constants.ts                 级别/风险方向等常量
        └── index.ts                     统一导出

### 关键组件职责（admin）

| 文件 | 作用 |
|---|---|
| components/AppLayout.tsx | 侧边栏 + 顶栏 + 退出登录 |
| components/RequireAuth.tsx | 未登录跳 /login |
| components/DeviceTable.tsx | 设备列表表格（含「基准线」列） |
| **components/BaselineModal.tsx** | ★ 基准线弹窗：查看 / 从档案导入 / 上传 WAV / 删除 |
| components/DeviceFormModal.tsx | 新增/编辑设备 |
| components/InmateDrawer / InmateTable / InmateFormModal | 犯人相关 |
| components/StaffTable / StaffFormModal / AreaFormModal | 狱警、监区 |
| components/ErrorAlert / EmptyState / badges / PageHeader | 通用 |

### 关键组件职责（screen）

| 文件 | 作用 |
|---|---|
| components/Header.tsx | 顶部标题 + 24h 分级统计 + 在线状态 |
| components/InmateColumn.tsx | 左栏犯人卡片（含最近偏离徽标） |
| components/MessageColumn.tsx | 中栏消息流（级别/偏离/**情绪徽标**） |
| components/RightColumn.tsx | 右栏三级判断 |
| components/DeviationBadge.tsx | 「偏离·亢奋 7.9」徽标 |
| **components/EmotionTendency.tsx** | ★ 情绪徽标「悲伤 90%」，只显示 >50% 的非平静 |
| components/SlangText.tsx | 黑话高亮 |
| components/Panel.tsx / lib/panelWindow.tsx | 栏位容器 + 全屏/画中画 |
| components/ErrorBar.tsx / LevelBadge / icons | 错误条、级别徽标、图标 |

---

## 3. 三个应用

### 3.1 管理后台 admin

路由（App.tsx）：

| 路径 | 页面 | 说明 |
|---|---|---|
| /login | LoginPage | 警号+密码换 JWT |
| /models | ModelsPage | 模型上线状态（默认首页） |
| /live | EmotionLivePage | 实时监控：录一段 → 基线偏离提示 |
| /manage/staff、/manage/staff/:id | StaffListPage / StaffDetailPage | 狱警管理 |
| /manage/areas、/manage/areas/:id | AreaListPage / AreaDetailPage | 监区管理 |
| /manage/inmates | InmateListPage | 犯人管理（抽屉看详情/消息/判断） |
| /manage/devices | DeviceListPage | **设备管理（含基准线）** |
| * | 重定向 /models | |

数据层约定：
- 所有接口封装在 **lib/portal.ts**，页面只调函数，不在页面里写 fetch；
- 查询用 TanStack Query：查询键形如 ["devices"]、["devices","baseline",id]、["inmates"]；写操作成功后 invalidateQueries 对应键 + refetch；
- 登录态：lib/auth.ts 把 token/user 存 localStorage；401 由 api 层统一清会话并跳登录；
- 写操作按钮按角色（root/leader/officer）隐藏或 disabled。

### 3.2 大屏 screen

- 单个页面：左（犯人）| 中（消息）| 右（三级判断），全屏展示；
- 数据：useScreenFeed 轮询 **GET /api/screen/state?limit=60**，页面可见 1 秒一次、隐藏 5 秒一次；失败保留旧数据并显示错误条；
- 点击犯人 → 中栏只看该犯人（再点「全部犯人」清除）；
- 每条消息的顺序：级别徽标 → 偏离徽标 → **情绪徽标**；
- 情绪徽标规则（2026-12-04 定）：
  1. 只取排名第一的分类（primary）；
  2. 置信度 **必须 > 50%**；
  3. **平静不显示**；
  4. 悬浮（title）里才有排名/依据/四维/偏离分/免责声明。
  代码入口：lib/emotion.ts 的 shouldDisplayTendency / tendencyOf / tendencyTitle。

### 3.3 实时监控 live（monitor.html）

- 入口 MonitorApp.tsx → EmotionLivePage.tsx；
- 调 /api/emotion/live/*（新建会话、上传基线、打分、状态）；
- 当前 8503 服务未安装，只有产物；要上线补 systemd 单元（deploy/wscf-portal-live.service）。

---

## 4. 接口与鉴权

| 项 | 约定 |
|---|---|
| Base URL | 相对路径 /api（同源）；shared/api.ts 已支持可选 baseUrl，未来分离可用 |
| 鉴权 | 后台：Authorization: Bearer JWT；大屏/监控：免登录 |
| 错误体 | { error: { code, message } }，ui 统一用 errorMessage(error) 显示 |
| 分页/筛选 | 查询参数（q、inmate_id、area_id、limit），后端返回 {items,total} |
| 契约文档 | docs/portal-api.md（改接口必须同步它） |

常用接口（后台）：
- POST /api/auth/login、GET /api/auth/me
- GET /api/models/status
- GET/POST/PUT/DELETE /api/staff、/api/areas、/api/inmates、/api/devices
- **GET/PUT/DELETE /api/devices/{id}/baseline**、GET /api/devices/baseline-profiles（2026-12-04 新增）
- GET/POST /api/emotion/live/*

大屏：
- GET /api/screen/state、POST /api/screen/read

---

## 5. 本地开发

### 方式 A（推荐，零后端依赖）：连接中心机 API

    cd web && pnpm install
    pnpm build            # 产出 apps/*/dist
    cd .. && bash scripts/portal/package_web.sh   # 汇总到 .deploy/web-dist 并打 tar
    bash scripts/web/start-gateway.sh             # 8511/8512/8513

前端产物 + /api 反代都在开发机，**不需要本地 PG/后端**，改完重新 build 即可。

### 方式 B：Vite dev + 本地后端

    cd web && pnpm dev:admin      # http://127.0.0.1:5173
    cd web && pnpm dev:screen     # http://127.0.0.1:5174

注意：两个 vite.config.ts 都写死把 /api 代理到 **127.0.0.1:9000**；
本地后端要起在 9000（scripts/portal/dev_server.sh 会起 admin=9000 / screen=9001，
且需要本地 PostgreSQL，DSN 默认 wscf/wscf_dev_pw@127.0.0.1:5432/wscf_portal）。

> 坑：dev 时 screen 页面会打 9000（不是 9001），要么改 vite 代理，要么只调 admin。

---

## 6. 构建与部署

### 6.1 构建

    cd web
    pnpm install
    pnpm -r typecheck      # 类型检查（CI 必跑）
    pnpm build             # admin + screen，产物在 apps/*/dist

### 6.2 方式一：开发机网关（当前方案，2026-12-04 起）

    bash scripts/portal/package_web.sh     # 生成 .deploy/web-dist/{admin,screen,live} + tar
    bash scripts/web/start-gateway.sh      # 后台起网关（8511 admin / 8512 screen / 8513 live）
    bash scripts/web/start-gateway.sh --status
    bash scripts/web/start-gateway.sh --stop

网关脚本：scripts/web/dev-gateway.mjs（0 依赖 Node）
- 静态托管 + SPA fallback + /api 反代到中心机（CENTER_HOST 可配，默认 192.168.1.156）
- 端口：ADMIN_PORT / SCREEN_PORT / LIVE_PORT
- 日志：.deploy/gateway.log；pid：.deploy/gateway.pid

> 注意：当前网关是**会话级后台进程**（重启开发机/会话结束会停），
> 交接后建议改成 systemd user 服务或 nginx（见附录 B）。

### 6.3 方式二：中心机 FastAPI 托管（旧方案，仍可用）

    bash scripts/portal/package_web.sh
    scp .deploy/web-dist.tar.gz wscf@192.168.1.156:/home/wscf/wscf/
    ssh wscf@192.168.1.156 'cd ~/wscf && rm -rf web-dist && tar xzf web-dist.tar.gz'
    ssh wscf@192.168.1.156 'sudo systemctl restart wscf-portal-admin wscf-portal-screen'

---

## 7. 常见坑（都是踩过的）

| 现象 | 原因 | 处理 |
|---|---|---|
| 页面 404 / 刷新后空白 | 静态服务器没做 SPA fallback | 网关已内置；nginx 要 try_files ... /index.html |
| 接口 404 或 CORS 报错 | 前端与 API 不同源，或反代没配 /api | 保持同源反代（网关/nginx），或在 api 层传 baseUrl |
| 登录后刷新掉登录 | token 没存住（隐私模式/localStorage 被禁） | lib/auth.ts 已做降级；检查浏览器设置 |
| 大屏没有情绪徽标 | 后端没算 emotion_detail（无基线/样本不足）或置信度 ≤50% / 平静 | 先用设备管理页校准基线；再看 /api/screen/state 里的 emotion_detail |
| 管理页「基准线」点不开 | 后端 8501 未更新（旧 web-dist/旧代码） | 重新部署 web-dist + 重启服务；确认 GET /api/devices 返回 baseline 字段 |
| 开发时 screen 调不到接口 | vite 代理写死 9000，screen 后端可能在 9001 | 改 vite.config.ts 或统一后端端口 |
| 上传 WAV 校准报 413/400 | 单段 >8MB，或超过 10 段，或不是 16bit PCM | 限制见后端 devices.py（BASELINE_MAX_FILES / BASELINE_MAX_BYTES） |
| 构建报 TS 错 | 本仓库 build 带 tsc --noEmit | 先 pnpm -r typecheck 修类型 |

---

## 8. 最近改动（2026-12-04，接手人重点看）

1. **设备管理页**（DeviceListPage.tsx + BaselineModal.tsx）
   - 设备表格新增「基准线」列：未建立 / 已建立（N 段 · quality · 时间）
   - 弹窗支持：查看 12 项基线值、从 Demo 档案导入、上传 1~10 段 WAV、删除
   - 后端接口：GET/PUT/DELETE /api/devices/{id}/baseline、GET /api/devices/baseline-profiles

2. **大屏情绪徽标**（EmotionTendency.tsx + lib/emotion.ts）
   - 规则：只显示排名第一、置信度 >50%、非「平静」
   - 悬浮可见排名/依据/四维/免责声明
   - 数据来源：message.emotion_detail（后端 pipeline 产出）

3. **前端部署方式**：从"中心机 FastAPI 托管"新增"开发机网关"（本文件 §6.2）

> 与后端契约相关：emotion_detail 结构见 shared/types.ts 的 EmotionDetail；字段有变更必须同步 docs/portal-api.md。

---

## 9. 交接清单

- [ ] 能打开 8511 / 8512 / 8513 三个地址
- [ ] 能跑 pnpm -r typecheck 与 pnpm build
- [ ] 知道「基准线弹窗」和「情绪徽标」的规则与代码位置
- [ ] 能在设备管理页给一台设备导入基线，并在大屏看到徽标
- [ ] 知道接口契约在哪（docs/portal-api.md）与错误体格式
- [ ] 知道发布方式（§6）与回滚方式（重新部署上一版 tar、重启服务）
- [ ] 知道网关是会话级进程，重启开发机后要重新 start-gateway.sh

---

## 10. 要不要用 Vue 重构？（建议：现在不要）

### 10.1 现状成本

| 项 | 数值 |
|---|---|
| 前端代码量 | 约 14600 行（admin 10932 / screen 3234 / shared 474） |
| 页面/组件 | 9 个后台页面 + 11 个大屏组件 + 若干通用组件 |
| 依赖生态 | AntD 5（表格/表单/弹窗/上传）、TanStack Query（缓存/失效/重试） |
| 已踩平的坑 | 类型契约、鉴权、轮询、全屏画中画、大屏深色样式、基准线弹窗 |

### 10.2 重写成 Vue 的代价

| 项 | 估计 |
|---|---|
| 纯重写（Vue3 + Element Plus + Pinia/Vue Query） | **4~6 周**（1 个熟手），不含联调 |
| 回归测试 | 1~2 周（7 个页面 × CRUD + 大屏 + 监控） |
| 期间双份维护 | 老 React 修 bug 要同步到新代码，容易分叉 |
| 风险 | 交接期重写 = 新旧两套都在改，最容易出事 |

### 10.3 更好的做法（推荐顺序）

1. **先不换框架**，用 1~2 周把「可维护性」补上：拆组件、补 README/类型、加 lint、加 CI（typecheck+build）、把 dev 代理端口改成环境变量；
2. 如果团队确实只熟 Vue：**不要重写存量**，用**增量替换**——新页面用 Vue 微前端/独立子应用挂在 nginx 下，老页面保持 React，等新页面稳定后再逐步迁移；
3. 只有在"前端只有 1~2 个页面、或要做成对外产品"时，全量重写才划算。当前 9+11 个页面/组件不满足这个条件。

**一句话**：把这 14600 行重写成 Vue，收益是"开发者熟悉度"，成本是 5~8 周且交接期风险最高；先把部署、文档、CI、类型这些"接手友好度"补齐，性价比高一个数量级。

---

## 附录 A：接口速查（前端实际调用）

    POST   /api/auth/login                 {police_id,password} -> {token,user}
    GET    /api/auth/me
    GET    /api/models/status
    GET    /api/devices                    -> {items:[{...,baseline}],total}
    POST   /api/devices
    PUT    /api/devices/{id}
    DELETE /api/devices/{id}
    GET    /api/devices/{id}/baseline      -> {exists,record,dims[]}
    PUT    /api/devices/{id}/baseline      {source:"profile",profile} | {source:"wav",files[]}
    DELETE /api/devices/{id}/baseline
    GET    /api/devices/baseline-profiles
    GET    /api/staff | /api/staff/{id}
    GET    /api/areas | /api/areas/{id}
    GET    /api/inmates | /api/inmates/{id} | /api/inmates/options
    GET    /api/emotion/live/status|baselines
    POST   /api/emotion/live/baseline|score
    GET    /api/screen/state?inmate_id=&limit=   （大屏，免登录）
    POST   /api/screen/read                      （大屏点击已读）

## 附录 B：nginx 等价配置（以后有 root 时替换网关）

    # 管理后台
    server {
      listen 8511;
      root /home/Nain_an/Games/WSCF/.deploy/web-dist/admin;
      location /api/ { proxy_pass http://192.168.1.156:8501; proxy_set_header Host $host; proxy_buffering off; }
      location / { try_files $uri $uri/ /index.html; }
    }
    # 大屏
    server {
      listen 8512;
      root /home/Nain_an/Games/WSCF/.deploy/web-dist/screen;
      location /api/ { proxy_pass http://192.168.1.156:8502; proxy_set_header Host $host; proxy_buffering off; }
      location / { try_files $uri $uri/ /index.html; }
    }
    # 实时监控
    server {
      listen 8513;
      root /home/Nain_an/Games/WSCF/.deploy/web-dist/live;
      location /api/ { proxy_pass http://192.168.1.156:8501; proxy_set_header Host $host; proxy_buffering off; }
      location / { try_files $uri $uri/ /index.html; }
    }

## 附录 C：回滚

- 前端回滚 = 换成上一版 .deploy/web-dist（或中心机旧 tar）后重启网关/服务；
- 后端接口回滚需同时回滚 web-dist，避免前端调不存在的字段（例如 emotion_detail）；
- 中心机旧方案回滚：替换 web-dist 目录 + restart wscf-portal-admin wscf-portal-screen。
