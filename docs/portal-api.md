# 监所管理 Portal · 前后端接口契约

状态：v1 定稿（2026-12-02）；2026-12-07/08 增量见 §12｜后端：`app/portal/`｜前端：`web/apps/admin`、`web/apps/screen`

## 0. 约定

| 项 | 约定 |
|---|---|
| Base URL | 同源 `/api`（生产：8501 后台 / 8502 大屏；开发：`web/apps/admin` Vite 端口 5173 代理到 `.156:8501`，`web/apps/screen` 端口 5174 代理到 `127.0.0.1:9000`） |
| 编码 | JSON UTF-8；时间字段统一 **BIGINT 毫秒时间戳**（core/public 表同口径） |
| 成功响应 | 直接返回业务对象（不再套 `{ok,data}`） |
| 错误响应 | `{"error":{"code":"E_XXX","message":"中文说明"}}`，HTTP 4xx/5xx |
| 鉴权 | `Authorization: Bearer <token>`；token 由 `POST /api/auth/login` 签发（HS256，复用现有 `app/auth.py` 与 `~/.config/wscf/jwt.secret`） |
| 公开接口 | `/api/health`、`/api/auth/login`、`/api/screen/*`、`/api/tree`、`GET /api/cells`、`GET /api/cells/{id}`、`GET /api/clues`、`GET /api/clues/{id}`、`GET /api/clues/{id}/related`（均仅内网） |
| 音频/复核 | `GET /api/clues/{id}/audio`、`POST /api/clues/{id}/review`：admin 模式需登录（任意角色），screen 模式免登录（见 §12.9） |
| 缓存 | `GET /api/screen/state` 带 `ETag`；请求带 `If-None-Match` 且内容未变时返回 `304`（无响应体） |
| 演示模式 | `WSCF_PORTAL_DEV=1` 且账号源不可用时，登录接受 `900001/123456`（root）、`900002/123456`（leader）、`900003/123456`（officer） |

## 1. 鉴权

### POST /api/auth/login（公开）
请求：`{"police_id":"900001","password":"123456"}`
响应：`{"token":"<jwt>","user":{...UserInfo}}`

```json
{
  "token": "eyJ...",
  "user": {
    "user_id": "U-001",
    "police_id": "900001",
    "name": "系统管理员",
    "role": "root",
    "role_label": "系统管理员",
    "staff_id": "900001",
    "room_scope": ""
  }
}
```
失败：401 `{"error":{"code":"E_AUTH_FAILED","message":"警号或密码错误"}}`

### GET /api/auth/me（需登录）
响应：`UserInfo`（同上 `user` 字段）。

## 2. 模型上线

### GET /api/models/status（需登录）
```json
{
  "generated_at": 1796183985943,
  "center": {
    "healthy": true, "version": "0.1.0", "uptime_s": 739,
    "flags": {"llm": true, "asr": true, "emotion": true, "vector": true, "edge": true, "db": true},
    "error": null
  },
  "edge": {"healthy": true, "uptime_s": 763, "error": null},
  "gpu": {"name": "NVIDIA GeForce RTX 5060", "used_mib": 6126, "total_mib": 8151, "util": 3},
  "models": [
    {"code":"llm","name":"Qwen2.5-7B-Instruct-AWQ","role":"大模型研判","location":"center","port":8000,"status":"online","detail":"vLLM 推理服务","latency_ms":12},
    {"code":"asr","name":"SenseVoice-Small","role":"语音转写","location":"center","port":8080,"status":"online","detail":"CPU 推理","latency_ms":11},
    {"code":"emotion","name":"情绪基准线（个人基线偏离）","role":"声学偏离研判 · 内置 DSP","location":"center","port":8080,"status":"online","detail":"内置 DSP · 个人基线偏离","latency_ms":11},
    {"code":"vector","name":"bge-m3","role":"黑话向量检索","location":"center","port":8080,"status":"online","detail":"CPU 推理","latency_ms":11},
    {"code":"kws","name":"sherpa-onnx KWS","role":"关键词唤醒","location":"edge","port":8765,"status":"online","detail":"边缘盒在线","latency_ms":8},
    {"code":"aed","name":"PANNs CNN14","role":"声学事件","location":"edge","port":8765,"status":"online","detail":"边缘盒在线","latency_ms":8}
  ]
}
```
- 模型元数据优先取 `model_service` 表，缺表/查询失败回退内置 6 条；`location=center` 的模型状态取 `WSCF_CENTER_API + /v1/health` 的 `flags`，`location=edge` 的取 `WSCF_EDGE_API + /health` 是否可达。
- `status`: `online | degraded | offline | unknown`；探测失败不抛错，返回对应状态并在 `detail` 写原因。
- 结果缓存 3 秒，避免页面轮询压垮 center-api。
- `gpu` 用 `nvidia-smi --query-gpu=name,memory.total,memory.used,utilization.gpu --format=csv,noheader,nounits`，2 秒超时，失败返回 null。

## 3. 狱警管理

### GET /api/staff?q=&area_id=（需登录）
响应：`{"items":[StaffBrief],"total":4}`
`StaffBrief`：`{staff_id, police_no, police_id, name, gender, rank, role, phone, status, joined_at, areas:[{area_id,code,name}], inmate_count, device_count, online_device_count, masked}`（`police_id` 与 `police_no` 同值，兼容两种字段名；`masked` 见 §12.9）

### GET /api/staff/{staff_id}（需登录）
响应：`StaffDetail` = `StaffBrief` + `areas: [{area_id, code, name, inmates: InmateWithDevices[], devices: DeviceBrief[]}]`
（用于「狱警 → 监区 → 犯人 → 设备」逐级下钻；其中 `devices` 是该监区未绑定到具体犯人的设备，通常为空数组）

## 4. 监区管理

### GET /api/areas（需登录）
响应：`{"items":[AreaBrief]}`
`AreaBrief`：`{area_id, code, name, building, floor, capacity, description, inmate_count, device_count, online_device_count, staff_count, unread_count, l1_count}`

### GET /api/areas/{area_id}（需登录）
响应：`AreaDetail`：`{area: AreaBrief, staff: StaffBrief[], cells: CellItem[], inmates: InmateWithDevices[], devices: DeviceWithInmate[]}`

## 5. 犯人管理

### GET /api/inmates?q=&area_id=&cell_id=（需登录）
响应：`{"items":[InmateWithDevices],"total":6}`
`InmateWithDevices`：`{inmate_id, inmate_no, name, gender, birth_date, area_id, area_name, area_code, cell_id, cell_name, room, bed, crime, sentence_start, sentence_end, risk_level, status, devices: DeviceBrief[], message_count, unread_count, last_message_at, last_level}`

> `cell_id/cell_name`：监室归属（`public.cell`）；`room` 文本保留兼容旧数据。列表支持 `?q=&area_id=&cell_id=` 过滤。

> 2026-12-03 起：普通转写消息的 `level` 为 `null`（正常/白字，不显示级别徽标）；只有偏离转写为 `level=3`（绿色），关键词/线索消息仍为 1/2/3。
（`sentence_start/end` 为 `YYYY-MM-DD` 字符串）

### GET /api/inmates/options（需登录）
设备改绑下拉用：`{"items":[{"inmate_id":"P-001","inmate_no":"2024001","name":"张某某","area_name":"一监区","cell_id":"C-001","cell_name":"07监室"}]}`

### GET /api/inmates/{inmate_id}（需登录）
响应：`{"inmate": InmateWithDevices, "recent_messages": MessageItem[], "recent_verdicts": VerdictItem[]}`（各最多 20 条，时间倒序）

## 6. 设备管理

### GET /api/devices?q=&inmate_id=&area_id=（需登录）
响应：`{"items":[DeviceWithInmate],"total":6}`
`DeviceWithInmate` = `DeviceBrief` + `{inmate_no, inmate_name, area_name}`

### GET /api/devices/{device_id}/baseline（需登录）
响应：`{"device_id":"DV-001","key":"cell-07-bed-01","exists":true,
"record":{"key","node_id","inmate_id","source","sample_count","quality","created_at","updated_at"},
"dims":[{"name":"f0_median","label":"音高","unit":"Hz","median":125.1,"mad":6.7}, ...]}`
（设备 ↔ 基线 1:1；key = `node_id`，缺省回退 `ip_address`，再回退 `device_id`；文件在 `sy_data/emotion_baselines/`）

### PUT /api/devices/{device_id}/baseline（角色 root/leader）
校准/覆盖基线，body 二选一：
- 从 Demo 档案导入：`{"source":"profile","profile":"demo"}`
- 上传 WAV 现场校准：`{"source":"wav","files":[{"name":"a.wav","b64":"<base64>"}]}`（1~10 段，单段 ≤8MB）
响应：`{"ok":true,"device_id","key","record","dims","warning"}`；`warning` 非空表示样本不足 5 段。

### DELETE /api/devices/{device_id}/baseline（角色 root/leader）
响应：`{"ok":true,"device_id","key"}`；删除后流水线按无基线处理（不再产生偏离证据）。

### PUT /api/devices/{device_id}/bind（需登录，角色 root/leader）
请求：`{"inmate_id":"P-002"}`（传 `null` 解绑）
响应：更新后的 `DeviceWithInmate`；403 `E_FORBIDDEN`。

### 6.1 设备新增辅助 / 探测 / 基线补充接口

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | /api/devices/suggest?area_id=&inmate_id= | 需登录 | 新增设备自动填充建议：`{ip_address, device_sn, node_id, taken_ips}` |
| GET | /api/devices/baseline-profiles | 需登录 | 可导入的 Demo 档案：`{items:[{name,samples,usable,quality}], total, root}` |
| GET | /api/devices/{device_id}/baseline-info | 需登录 | 声线基准页数据：`{device:{device_id,node_id,inmate_id,inmate_name}, inmate:{inmate_id,inmate_no,name}\|null, baseline:{key,quality,sample_count,updated_at,created_at,source,dimensions}\|null}`；无基线 200 + `baseline:null` |
| POST | /api/devices/probe | root/leader | 主动 ping/TCP 探测全部设备并写回 `device.status`：`{items:[{device_id,ip,online,method}], total, online_count, offline_count, elapsed_ms, probed_at}` |
| POST | /api/devices/{device_id}/record-baseline | root/leader | 调板子录制建基线，body `{seconds?}`（默认 6，范围 1~30）；成功返回 `{ok, device_id, key, baseline(摘要), dimensions, quality, sample_count, device, warning}` |

> 设备列表 `GET /api/devices` 每行额外附带 `baseline`（摘要或 `null`）与 `inmate`（`{inmate_id,inmate_no,name}` 或 `null`）；`ip_address` 一直在 `DeviceBrief` 中返回。

### 6.2 实时偏离试验接口（/api/emotion/live，需登录）

8501 独立页 `/live`（不在侧边栏）使用的试验链路，数据只在会话内存与 `sy_data/emotion_baselines/` 共享文件，不落 PostgreSQL。路由：`POST /api/emotion/live/baseline`、`POST /api/emotion/live/score`、`GET /api/emotion/live/status`、`GET /api/emotion/live/baselines`、`DELETE /api/emotion/live/baseline/{key}`、`DELETE /api/emotion/live/session/{session_id}`。字段与错误码详见 [emotion-baseline-integration.md](emotion-baseline-integration.md)。

## 7. 大屏（免登录）

### GET /api/screen/state?inmate_id=&area_id=&cell_id=&limit=60
- `inmate_id` 可选：给了则 `messages` 只返回该犯人的消息；否则返回全部犯人最近消息混排。
- `area_id` / `cell_id` 可选：按监区/监室限定范围（犯人人卡、`messages`、`clues`、`stats` 一起过滤；`verdicts` 仍为最近 30 条）。两参数都不传时不过滤（与不传参一致）。
- `limit` 默认 60（最大 200）。
- `clues`：待复核线索最近 30 条，结构同 `GET /api/clues` 的 `{items,total}`，同样受 `area_id`/`cell_id`/`inmate_id` 过滤。
- `inmates[].cell_id/cell_name`：犯人的监室归属（`public.cell`）；`device` 为 `DeviceBrief`（含 `ip_address`）。
- `messages[].acoustic_tags`：声学事件标签；当前后端固定返回空数组（P4 再填）。
- ETag：响应体 JSON 的 `sha1` 前 16 位，形如 `"abc123"`；未变化时 304。
- 顶层另有 `inmate_id` / `area_id` / `cell_id` 回显当前范围（未传时为 `null`）。

```json
{
  "generated_at": 1796183985943,
  "inmate_id": "P-001",
  "inmates": [
    {
      "inmate_id": "P-001", "inmate_no": "2024001", "name": "张某某",
      "area_name": "一监区", "room": "07监室", "cell_id": "C-001", "cell_name": "07监室", "bed": "01床", "risk_level": "medium",
      "device": {"device_id":"DV-001","device_sn":"XIAO-S3-001","name":"07监室-01床 拾音终端","type":"microphone","model":"XIAO ESP32S3 Sense","node_id":"cell-07-bed-01","ip_address":"192.168.1.101","location":"07监室-01床","status":"online","online":true,"last_seen_at":1796183900000,"area_id":"A-01","inmate_id":"P-001"},
      "message_count": 12, "unread_count": 3,
      "unread": {"l1": 1, "l2": 0, "l3": 2},
      "last_message_at": 1796183900000, "last_level": 1
    }
  ],
  "messages": [
    {
      "message_id": 101, "ts": 1796183900000,
      "text": "我不想活了，明天就上路。",
      "level": 1, "category": "suicide", "category_zh": "自杀风险",
      "inmate_id": "P-001", "inmate_name": "张某某",
      "device_id": "DV-001", "device_sn": "XIAO-S3-001", "node_id": "cell-07-bed-01",
      "emotion": "低落",
      "emotion_score": 9.52,
      "emotion_detail": {
        "version": 1, "primary": "悲伤", "confidence": 99.0,
        "ranking": [{"state":"悲伤","confidence":99.0},{"state":"焦虑","confidence":0.5},{"state":"愤怒","confidence":0.1}],
        "evidence": ["音高显著降低","语速降低","音量降低","语调降低"],
        "dims": {"pitch":{"z":-4.0,"level":"显著降低","change":"-26.5%"},"rate":{"z":-3.4,"level":"显著降低","change":"-35.3%"},
                 "loudness":{"z":-4.0,"level":"显著降低","change":"-8.0 dB"},"intonation":{"z":-1.8,"level":"降低","change":"-64.7%"}},
        "deviation": 12.97, "level": "alarm", "tail_rise_hz": -3.2, "needs_text": false
      },
      "slang": [{"term":"上路","meaning":"指自杀或寻短见"}],
      "acoustic_tags": [],
      "clue_id": "C-000123", "is_read": false
    }
  ],
  "verdicts": [
    {
      "clue_id": "C-000123", "ts": 1796183900000, "level": 1,
      "category": "suicide", "category_zh": "自杀风险",
      "summary": "转写中出现轻生表达，建议立即核查。",
      "inmate_id": "P-001", "inmate_name": "张某某", "room": "07监室",
      "status": "new", "acked": false
    }
  ],
  "clues": {
    "items": [
      {"clue_id": "C-000123", "ts": 1796183900000, "level": 1, "risk_dir": "suicide", "risk_label": "自杀风险", "room": "07监室", "inmate_id": "P-001", "inmate_name": "张某某", "grade_status": "待复核", "audio_available": true, "demo": false}
    ],
    "total": 1
  },
  "stats": {"l1": 5, "l2": 8, "l3": 20, "total": 33}
}
```
- `emotion_detail`（v10，2026-12-04）：情绪五分类倾向（`app.emotion_profile`）。无基线/旧数据为 `null`；
  大屏只在 `primary !== "平静"` 时显示「悲伤 99%」这类徽标，完整排名/依据/四维放悬浮提示。
- `stats`：最近 24 小时 `message` 计数（`l1/l2/l3` 为对应等级，`total` 为全部消息、含 `level=null` 的普通转写；大屏顶部/左栏汇总用）。
- `verdicts`：最近 30 条三级判断，**时间倒序（最新在上）**。

### POST /api/screen/read（公开）
请求：`{"inmate_id":"P-001"}`
响应：`{"ok":true,"updated":3}`（把该犯人未读消息置为已读；大屏点击犯人时调用）

## 8. 健康检查

### GET /api/health（公开）
响应：`{"ok":true,"db":true,"sqlite":true,"version":"0.1.0","ts":1796183985943}`

- `db`：Portal 主库（PostgreSQL）可用；`sqlite`：当前登录账号源可用（`WSCF_PORTAL_ACCOUNT_SOURCE=postgres` 时实际查 `core.users`，字段名沿用 `sqlite`）。

## 9. 数据库

Schema：`app/portal/sql/schema.sql`；基础种子：`app/portal/sql/seed.sql`（监区/狱警/犯人/设备/模型元数据/黑话示例）。

表关系：

```
prison_area 1─N cell 1─N inmate
staff N─M prison_area
inmate 1─1 device（部分唯一索引强制 1:1）
inmate 1─N message
verdict（线索镜像）N─1 inmate / device
slang、model_service、ingest_state、audit_log
```

- `public.cell`（v4，2026-12-07）：`cell_id`(PK) / `area_id` / `name` / `capacity` / `status` / `deleted_at` / `created_at`；同监区内未删除监室名唯一；软删。
- `public.inmate.cell_id`：指向监室；portal 启动时按 `inmate.area_id + room` 幂等回填；`inmate.room` 文本保留兼容旧数据。
- `inmate.area_id` 仍保留；通过监室分配时后端按 `cell_id` 反推监区（PUT 未传 `cell_id` 时保留原监室）。

## 10. 环境变量（`config/portal.env`，已 gitignore）

```
WSCF_PORTAL_DSN=postgresql://wscf:***@127.0.0.1:5432/wscf_portal   # PG 在 .156
WSCF_CENTER_API=http://192.168.1.142:8080                            # wscf-api 判断机
WSCF_EDGE_API=http://127.0.0.1:8765                                  # 边缘与 portal 同机 .156
WSCF_SQLITE_PATH=/home/xb/wscf/data/wscf.db                          # SQLite 账号源 / 旧 ingest 源回退路径
WSCF_PORTAL_MODE=admin|screen      # systemd 单元里设置
WSCF_PORTAL_WEB_DIST=/home/wscf/wscf/web-dist/admin
WSCF_PORTAL_ACCOUNT_SOURCE=auto|postgres|sqlite   # 默认 auto：有 DSN 用 PG
WSCF_PORTAL_DEV=0|1                # 1=本地开发回退演示账号
WSCF_RECORD_API=http://192.168.1.100                  # 声线基准「板子录制」，缺省回退 WSCF_EDGE_API
WSCF_EDGE_CLIP_TOKEN=<边缘片段 token>                  # 音频代理用 X-Edge-Token 透传
WSCF_CENTER_STREAM_CONNECT_TIMEOUT=3                  # 大屏 SSE 代理连接超时（秒）
WSCF_CENTER_STREAM_READ_TIMEOUT=30                    # 大屏 SSE 空闲读超时（秒）
WSCF_CENTER_STREAM_MAX_S=600                          # 大屏 SSE 单连接最长存活（秒）
WSCF_CENTER_SERVICE_TOKEN=wscf-service-local          # 代理中心 /v1/stream 时的 X-Service-Token
```

## 11. 管理端 CRUD（v2，2026-12-02）

> 设备与犯人 **1:1**：一台设备最多绑一名犯人，一名犯人最多绑一台设备。
> 设备统一为拾音终端（`type='microphone'`），`ip_address` 为固定 IP；`node_id` 缺省自动等于 `ip_address`，也可显式填写现场固件上报的节点标识（如 `cell-07-bed-01`）。
> 删除一律**软删**（写 `deleted_at`），列表默认不返回已删除记录；写操作记 `audit_log`。
> 写接口要求登录且角色为 `root` / `leader`；`officer` 只读（403 `E_FORBIDDEN`）。

### 11.1 狱警

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/staff` | 新增狱警 |
| PUT | `/api/staff/{staff_id}` | 编辑狱警（含管理监区替换） |
| DELETE | `/api/staff/{staff_id}` | 软删狱警 |

请求体（POST/PUT 同构）：

```json
{
  "police_no": "900105",
  "name": "周明",
  "gender": "男",
  "rank": "一级警员",
  "role": "民警",
  "phone": "13800000105",
  "status": "on_duty",
  "area_ids": ["A-01"],
  "primary_area_id": "A-01"
}
```

响应：创建/更新后的 `StaffBrief`；删除返回 `{"ok": true}`。校验：`police_no` 唯一、`name` 必填、`area_ids` 必须存在。

### 11.2 监区

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/areas` | 新增监区 |
| PUT | `/api/areas/{area_id}` | 编辑监区 |
| DELETE | `/api/areas/{area_id}` | 软删监区（仍有在押犯人/设备/狱警时返回 409 `E_AREA_IN_USE`） |

请求体：`{code, name, building?, floor?, capacity?, description?}`，`code` 唯一、`name` 必填。

### 11.3 犯人

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/inmates` | 新增犯人 |
| PUT | `/api/inmates/{inmate_id}` | 编辑犯人 |
| DELETE | `/api/inmates/{inmate_id}` | 软删犯人（仍绑定设备时返回 409 `E_INMATE_HAS_DEVICE`） |

请求体：`{inmate_no, name, gender?, birth_date?, crime?, sentence_start?, sentence_end?, area_id?, cell_id?, room?, bed?, risk_level?, status?}`；`inmate_no` 唯一、`name` 必填。日期为 `YYYY-MM-DD`。`cell_id` 指向监室（area_id 由监室推导；PUT 未传 `cell_id` 时保留原监室）；`room` 文本保留兼容旧数据。

### 11.4 设备（拾音终端）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/devices` | 新增设备 |
| PUT | `/api/devices/{device_id}` | 编辑设备（名称/编号/IP/监区/位置/绑定犯人） |
| PUT | `/api/devices/{device_id}/bind` | 绑定/解绑犯人（`{"inmate_id": "P-001"}` 或 `null`） |
| DELETE | `/api/devices/{device_id}` | 软删设备 |

请求体：

```json
{
  "device_sn": "XIAO-S3-007",
  "name": "02监室-01床 拾音终端",
  "ip_address": "192.168.1.107",
  "node_id": "cell-02-bed-01",
  "area_id": "A-01",
  "cell_id": "C-002",
  "inmate_id": "P-002",
  "location": "02监室-01床",
  "model": "XIAO ESP32S3 Sense"
}
```

- `ip_address`：必填，IPv4 格式；同一时间不能重复（软删的不算）。
- `node_id`：可选；缺省 = `ip_address`。现场固件上报的节点标识不是 IP 时必须显式传（只允许字母/数字/点/下划线/冒号/横线，≤64 字符）；未删除内唯一，重复 409 `E_DUPLICATE`。床位级设备规则为 `cell-<监室号>-bed-<床号>`。
- `device_sn`：必填且唯一（软删的不算）。
- `cell_id`：可选，设备所在监室（v6 床位级设备；旧设备可空，校验/换监跟随时按 `node_id` / `location` 兜底解析）。
- `inmate_id`：可选；绑定冲突（该犯人已有设备 / 设备已绑他人）返回 409 `E_BINDING_CONFLICT`。
- `area_id` 缺省时按监室（其次犯人）所在监区填充；显式 `area_id` 与 `cell_id` 所属监区不一致返回 400。
- 绑定校验（2026-12-15 设备/罪犯绑定规则）：设备只能绑定同监室的犯人；双方床位都能解析时还必须同床位；否则 400 `E_INVALID_PAYLOAD`。不绑定（`inmate_id=null` / 空床）允许；解绑保留设备位置。
- 犯人换监/换床（PUT `/api/inmates/{id}` 的 `area_id/cell_id/bed` 变化）时绑定保留：自动同步设备 `area_id/cell_id/location`，`node_id` 不变，并写审计 `device.follow_transfer`（actor=系统）。
- 响应：`DeviceWithInmate`（含 `ip_address`）。

### 11.5 列表与详情

- 所有列表默认过滤 `deleted_at IS NULL`；`GET /api/devices` 每行返回 `ip_address`，并附带 `baseline` 摘要与 `inmate` 对象（见 §6.1）。
- `GET /api/models/status?force=1`：跳过 3 秒探测缓存，用于模型页「点击上线/重新检测」。

### 11.6 错误码

| code | HTTP | 场景 |
|---|---|---|
| `E_INVALID_PAYLOAD` | 400 | 字段缺失/格式错误（含 IPv4 格式） |
| `E_DUPLICATE` | 409 | 编号/IP/警号等唯一冲突 |
| `E_BINDING_CONFLICT` | 409 | 设备↔犯人 1:1 冲突 |
| `E_INMATE_HAS_DEVICE` | 409 | 删除仍绑定设备的犯人 |
| `E_AREA_IN_USE` | 409 | 删除仍有犯人/设备/狱警的监区 |
| `E_NOT_FOUND` | 404 | 目标不存在或已删除 |
| `E_FORBIDDEN` | 403 | officer 尝试写操作 |
| `E_MASKED_INPUT` | 400 | 脱敏视图（非 root）写回含 `*` 的姓名/警号/手机 |
| `E_AUTH_REQUIRED` | 401 | 未登录 / token 过期 |
| `E_AUTH_FAILED` | 401 | 警号或密码错误 |
| `E_AUTH_UNAVAILABLE` | 503 | 账号源不可用且未开启 `WSCF_PORTAL_DEV` |
| `E_CELL_NOT_EMPTY` | 409 | 删除仍有在押犯人的监室 |
| `E_DUPLICATE_TERM` | 409 | 黑话 term 重复 |
| `E_CORPUS_INVALID` | 500 | 黑话语料 JSON 损坏，拒绝写入 |

## 12. 2026-12-07/08 重构新增/变更接口（8501/8502）

总表：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/screen/stream | 大屏 SSE 变更通知（portal 代理中心 /v1/stream，免登录） |
| GET | /api/tree | 监区→监室→犯人树（免登录） |
| GET/POST/PUT/DELETE | /api/cells | 监室 CRUD；读免登录，写 root/leader；有犯人 409 E_CELL_NOT_EMPTY |
| GET | /api/inmates?area_id=&cell_id= | 犯人列表过滤；item 含 cell_id/cell_name |
| POST/PUT | /api/inmates | 接受 cell_id（area_id 由监室推导；PUT 未传 cell_id 时保留原监室） |
| GET | /api/devices/{id}/baseline-info | 设备基线四维 + 绑定犯人；无基线 200 + baseline:null |
| POST | /api/devices/{id}/record-baseline | body {seconds?}；调 WSCF_RECORD_API（默认回退 WSCF_EDGE_API）录制并建基线 |
| GET | /api/clues?area_id=&cell_id=&inmate_id= | 线索列表新增范围过滤（与 status/level/room/only_new 可组合） |
| GET | /api/clues/{id}/related | 解释面板数据：factors/相关消息/context_refs/audio_url/7B·4B·原文引用 |
| GET | /api/clues/{id}/audio | 代理边缘片段回放（admin 需登录，screen 免登录），写 `audit_log(action=audio.play)` |
| POST | /api/clues/{id}/review | 复核/关闭线索（admin 需登录，screen 免登录），写 `core.clues` 与 `audit_log` |
| GET/POST/PUT/DELETE | /api/rules/slang | 黑话 CRUD（meaning/条件；写仅 root；原子写+备份+审计） |
| GET | /api/screen/state?area_id=&cell_id=&inmate_id= | 大屏快照按范围过滤（inmates/messages/clues/stats） |

### 12.1 GET /api/screen/stream（公开，SSE）

大屏实时刷新的变更通知。浏览器只连同源 portal，portal 再向中心 `WSCF_CENTER_API + /v1/stream` 建立上游 SSE，避开浏览器直连 .142 的 CORS/网络限制。

- 响应：`text/event-stream`；上游命名事件（`clue.created` / `alarm.triggered` / `system.status` 等）到 portal 后统一改写为 **`screen.changed`**，`data` / `id` / `retry` / 注释行原样保留。
- 事件体不承载业务数据；前端收到任意一条 `screen.changed` 后重拉一次 `GET /api/screen/state`（带 ETag）。
- 断线重连：前端 EventSource 断线后指数退避重连（1s 起、上限 15s，±15% 抖动）；重连窗口内回退 1s 轮询 `state`。支持 `Last-Event-ID` 请求头（优先）或 `?last_event_id=` 查询参数，原样转发上游。
- 上游请求头：`Accept: text/event-stream`、`Cache-Control: no-cache`、`X-Service-Token: $WSCF_CENTER_SERVICE_TOKEN`（缺省 `wscf-service-local`）。
- 上游返回非 200：返回一条 `event: screen.error`（data 为 `{"code":"E_CENTER_STREAM","message":"中心事件流不可用（HTTP N）"}`）后结束连接；未配置 `WSCF_CENTER_API` 时直接 503 `E_CENTER_UNAVAILABLE`。前端据此回退 1s 轮询。
- 超时（环境变量）：`WSCF_CENTER_STREAM_CONNECT_TIMEOUT`（默认 3s）、`WSCF_CENTER_STREAM_READ_TIMEOUT`（空闲读，默认 30s）、`WSCF_CENTER_STREAM_MAX_S`（单连接总时长，默认 600s）。
- 响应头：`Cache-Control: no-cache`、`X-Accel-Buffering: no`。

示例：

```bash
curl -sN --max-time 3 http://127.0.0.1:8502/api/screen/stream
# event: screen.changed
# data: {...}
```

> 数据接口仍是 HTTP 拉取；SSE 只是“变更通知”，不替代 `/api/screen/state`。

### 12.2 GET /api/tree（公开）

监区 → 监室 → 犯人三级树，供 8502 左栏使用；只含未删除数据，未分配监室的犯人不进树。

响应为数组（不再包 `{items}`）：

```json
[
  {
    "area_id": "A-01",
    "code": "A01",
    "name": "一监区",
    "cells": [
      {
        "cell_id": "C-001",
        "name": "07监室",
        "status": "normal",
        "inmates": [
          {"inmate_id": "P-001", "inmate_no": "2024001", "name": "张某某", "status": "in_custody", "risk_level": "medium"}
        ]
      }
    ]
  }
]
```

### 12.3 /api/cells 监室 CRUD

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | /api/cells?area_id= | 公开 | 监室列表 `{items, total}`；可按监区过滤 |
| POST | /api/cells | root/leader | 新增监室，返回 `CellItem` |
| GET | /api/cells/{cell_id} | 公开 | `{cell: CellItem, inmates: InmateWithDevices[]}` |
| PUT | /api/cells/{cell_id} | root/leader | 部分更新（name/capacity/status），返回 `CellItem` |
| DELETE | /api/cells/{cell_id} | root/leader | 软删；仍有未删除犯人时 409 `E_CELL_NOT_EMPTY` |

`CellItem`：`{cell_id, area_id, area_code, area_name, name, capacity, status, inmate_count, created_at}`。

POST 请求体：`{area_id, name, capacity?, status?}`（area 必填且存在；同监区内未删除监室名唯一，重复 409 `E_DUPLICATE`）。PUT 只传要改的字段。

### 12.4 犯人列表/写接口的监室字段

- `GET /api/inmates?q=&area_id=&cell_id=`：新增 `cell_id` 过滤；item 含 `cell_id / cell_name`。
- `POST /api/inmates`、`PUT /api/inmates/{inmate_id}`：接受 `cell_id`；`area_id` 由监室推导；PUT 未传 `cell_id` 时保留原监室。
- `room` 文本保留兼容旧数据。

### 12.5 GET /api/clues?area_id=&cell_id=&inmate_id=

| 参数 | 说明 |
|---|---|
| `status` | `all`（默认）/ `pending` / `reviewed` / `closed` |
| `level` | `1` / `2` / `3` |
| `levels` | 多选等级：`levels=1,2`（逗号分隔）或 `levels=1&levels=2`；与 `level` 同时传时以 `levels` 为准 |
| `risk_dir` | 风险方向：`escape`（单值）或 `escape,contraband`（逗号分隔多值，也兼容重复参数）；取值 `suicide` / `self_harm` / `assault` / `danger` / `escape` / `contraband` / `collusion`（+`none`）；与 `level`/`levels` 等其余条件取交集（AND）；非法值 400 `E_INVALID_PAYLOAD`；不传时不过滤 |
| `room` | 监室名称（`COALESCE(clue.room, inmate.room)`） |
| `area_id` / `cell_id` / `inmate_id` | 左树范围过滤；分别对应 `inmate.area_id` / `inmate.cell_id` / `inmate.inmate_id`，可与 `only_new` 组合 |
| `only_new` | `1` 只返回 `grade_status` 非空的新规则线索 |
| `limit` | 默认 50，最大 200 |

响应：`{"items":[ClueItem], "total": N}`，按 `ts DESC`。

`ClueItem`：`{clue_id, ts, level, risk_dir, risk_label, room, inmate_id, inmate_name, chair_summary, grade_status, demo, audio_available, context_refs, session_id, night, rule_version, time_label, evidence[]}`；`evidence[]` 为 `{factor,label,weight,detail}` 摘要（无 `core.evidence` 时由风险方向/判级摘要回退生成）。

`GET /api/clues/{id}`（公开）返回 `ClueItem` + `node_id` + `review_result` / `reviewed_by` / `reviewed_at`，以及 `message`（按 `clue_id` 或 `node_id+ts` 关联到的 `MessageItem`，无则 `null`）。

### 12.6 GET /api/clues/{id}/related（公开，解释面板）

返回“为什么是这条线索/这个等级”的全部数据。线索不存在 404 `E_NOT_FOUND`。

```json
{
  "clue": {
    "clue_id": "C-000123", "level": 2, "risk_dir": "assault",
    "risk_label": "伤人风险", "room": "07监室",
    "inmate_id": "P-001", "inmate_name": "张某某", "ts": 1796183900000,
    "grade_status": "待复核", "demo": false, "audio_available": true
  },
  "factors": [
    {"factor": "semantic", "label": "上下文语义判定为「实时风险」：7B=实时…", "weight": 0.8, "detail": "上下文语义判定为「实时风险」：7B=实时风险；4B=转述；原文引用：「他说再过来就捅死他」"},
    {"factor": "hard_signal", "label": "硬信号", "weight": 0.25, "detail": "证据分 65/100（语义=实时风险40 + 硬信号25）；封顶：无；等级：L2。"}
  ],
  "messages": [
    {"message_id": 101, "ts": 1796183900000, "text": "再过来我捅死你",
     "node_id": "cell-07-bed-01", "role": "trigger",
     "audio_available": true, "audio_url": "/api/clues/C-000123/audio"}
  ],
  "context_refs": [
    {"role": "prev", "ts": 1796183840000, "text": "你今天怎么回事"},
    {"role": "current", "ts": 1796183900000, "text": "再过来我捅死你"}
  ],
  "audio_url": "/api/clues/C-000123/audio"
}
```

字段口径：

| 字段 | 说明 |
|---|---|
| `clue` | 线索摘要（与列表 `ClueItem` 同口径，裁剪为解释面板所需字段） |
| `factors[]` | `{factor,label,weight,detail}`；来自 `core.evidence` 的 etype/proposition/reliability，`context_trace` 会展开成逐项因子；weight 为 0~1 展示权重，前端换算占比 |
| `messages[]` | 只含“导致该等级”的触发句/证据句：`role=trigger`（`clue.event_ids` → message）或 `role=evidence`（证据音频/引文命中）；**不含上下文句** |
| `context_refs[]` | `{role:"prev"\|"current"\|"next", ts, text}`，来自 `core.clues.context_refs` |
| `audio_url` | 统一 `/api/clues/{id}/audio`；`audio_available` 表示是否真有音频 |

**7B/4B/quote（双模型委员会）**：后端在语义证据（`core.evidence.etype=semantic`）的 proposition 中写入；该文本会出现在 `related.factors[].detail`，`GET /api/clues/{id}` 的 `evidence[].detail` 也会展示同一段 proposition（详情最多返回前 4 条证据）：

```text
上下文语义判定为「实时风险」：7B=实时风险；4B=转述；原文引用：「他说再过来就捅死他」
```

- `7B`：主模型（精度门），结论标签见下方语义标签；
- `4B`：次模型（召回），单模型不可用时可能缺失；
- `原文引用`：`evidence_quote`，后端已校验必须能在原文/上下文中找到，找不到时写“无可用原文引用”；
- **一致性**：前端由 7B/4B 结论是否相同推导（相同=一致，不同=不一致并提示人工复核）；单模型时无法比较。
- 语义标签：`real_risk`=实时风险、`reported`=转述、`fiction`=影视、`joke`=玩笑、`test`=测试、`uncertain`=不确定、`unavailable`=语义不可用。`unavailable`/缺失不会在面板里显示成结论，视为「未提供」。
- 旧线索/无语义证据时 factors 可能退化为风险方向/判级摘要，面板降级显示“未包含双模型结论”，接口本身仍 200。

### 12.7 /api/rules/slang 黑话 CRUD

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | /api/rules/slang | 需登录 | 读语料：`{path, updated_at, festivals, terms, warnings}` |
| POST | /api/rules/slang | **仅 root** | 新增 term；term 重复 409 `E_DUPLICATE_TERM`，非法/空 term 400 |
| PUT | /api/rules/slang/{id} | **仅 root** | 部分字段更新；不存在 404 `E_NOT_FOUND` |
| DELETE | /api/rules/slang/{id} | **仅 root** | 删除；不存在 404 |

请求体（POST/PUT 同构，PUT 可只传部分字段）：

```json
{
  "term": "上山",
  "meaning": "指越狱/逃跑的隐语",
  "category": "越狱",
  "severity": "high",
  "weight": 0,
  "conditions": {"months": [], "festivals": [], "time_windows": [], "rooms": [], "required_context": [], "exclude_context": []},
  "aliases": ["上山去"],
  "asr_variants": [],
  "match": {"mode": "substring", "case_sensitive": false},
  "risk_dir": "escape",
  "season_note": "",
  "source": "后台录入",
  "enabled": true
}
```

响应：

- POST/PUT：`{ok:true, item: SlangTerm, path, updated_at}`；
- DELETE：`{ok:true, id, deleted:true, path, updated_at}`。

`GET` 的 `terms[]` 为归一化后的 `{id, term, meaning?, aliases, category, severity, weight, conditions, season_note, source, enabled}`；`id` 由服务端生成/维护，请求体传 `id` 返回 400 `E_INVALID_PAYLOAD`；写入时未识别的扩展字段会原样落盘，但不在 GET 归一化结果中展开。

写行为：单进程内串行锁 → 写前备份 `config/slang_terms.json.bak` → 同目录 tmp + fsync + `os.replace` 原子写 → `audit_log(action=rules.slang.create|update|delete)`。语料文件损坏时拒绝写入（500 `E_CORPUS_INVALID`），绝不覆盖坏文件。黑话在判级中**只做展示注释、0 分**；语料由 `wscf-slang-sync.timer` 同步到 .142。

### 12.8 GET /api/screen/state 范围参数

`GET /api/screen/state?inmate_id=&area_id=&cell_id=&limit=60`

- `inmate_id`：只返回该犯人的 `messages`；
- `messages` 只含真实语音转写（`source` 非 `clue`）；判级系统摘要（`source='clue'`）不再下发，列表与 total 同口径（`GET /api/screen/messages` 同）；
- `area_id` / `cell_id`：按监区/监室取在押犯人集合，再过滤 `inmates`、`messages`、`clues`、`stats`；`verdicts` 仍为最近 30 条（不随范围过滤）；
- 三个参数都不传时不过滤；
- `limit` 默认 60、最大 200；
- 顶层返回 `inmate_id/area_id/cell_id` 回显；ETag 按去掉 `generated_at` 的响应体计算，未变化 304。

### 12.9 鉴权与错误码

- 公开（内网）：`/api/health`、`/api/auth/login`、`GET /api/tree`、`GET /api/cells`、`GET /api/cells/{id}`、`GET /api/clues`、`GET /api/clues/{id}`、`GET /api/clues/{id}/related`、`/api/screen/state`、`/api/screen/stream`、`POST /api/screen/read`、`/api/history/*`（只读历史记录）。
- 需登录：`/api/auth/me`、`/api/models/status`、staff/areas/inmates/devices 的列表详情、设备基线与声线接口、`GET /api/rules/slang`、`/api/emotion/live/*`。
- 管理端写操作：`root` / `leader`（staff/areas/inmates/devices/cells/baseline/record-baseline/probe）；黑话 CRUD 仅 `root`；`officer` 只读（403 `E_FORBIDDEN`）；非 root 写回含 `*` 的脱敏字段返回 400 `E_MASKED_INPUT`。
- 线索复核 `POST /api/clues/{id}/review` 与音频 `GET /api/clues/{id}/audio`：admin 模式需登录（任意角色），screen 模式免登录且 actor 记 `screen`。
- staff 列表/详情：非 root 返回脱敏 name/police_no/phone + item.masked=true；root 全量。

### 12.10 GET /api/clues/{id}/audio（音频回放）

portal 代理边缘片段 `GET {WSCF_EDGE_API}/v1/clips/{clip_ref}`，成功时原样返回 `audio/wav`（`Content-Disposition: inline`、`Cache-Control: no-store`）并写 `public.audit_log(action=audio.play)`。

- clip_ref：优先 `core.clues.audio_ref`，为空时回退 `event_ids[0] → core.events.clip_ref`。
- 边缘鉴权：portal 配置 `WSCF_EDGE_CLIP_TOKEN` 时以 `X-Edge-Token` 透传。
- 错误：线索不存在 404 `E_NOT_FOUND`；无线索片段 404 `E_NO_AUDIO`；边缘 404 → 404 `E_AUDIO_NOT_FOUND`；边缘 410 → 404 `E_AUDIO_EXPIRED`；边缘 403/5xx/不可达 → 502 `E_AUDIO_UNAVAILABLE`。

### 12.11 POST /api/clues/{id}/review（线索复核）

请求：`{"status":"reviewed"|"closed","note":"可选"}`；`status` 只接受 `reviewed`/`closed`，否则 400 `E_INVALID_PAYLOAD`。

- 写 `core.clues.grade_status`（`已复核` / `关闭`）、`review_result`（note 优先）、`reviewed_by`、`reviewed_at`，并写 `audit_log(action=clue.review)`。
- 响应：更新后的线索详情（与 `GET /api/clues/{id}` 同结构）；线索不存在 404 `E_NOT_FOUND`。
- 鉴权：admin 模式需登录（任意角色），screen 模式免登录且 actor 记 `screen`。


## 13. 值班历史记录（2026-12-15）

需求：[plan/大屏去规则化与历史记录-需求-2026-12-15.md](plan/大屏去规则化与历史记录-需求-2026-12-15.md) §3。只读接口，不改表结构；8502 大屏「历史记录」全屏页使用，免登录（与 /api/clues 同口径）。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/history/clues | 线索判级：筛选 + 分页 + summary；join public.device / public.inmate / cell / prison_area |
| GET | /api/history/messages | 消息：筛选 + 分页；显式排除 source='clue' 的系统判级摘要 |
| GET | /api/history/rules | 规则命中：从 core.clues.explain 聚合清单/统计/最近样例/近 30 天趋势 |
| GET | /api/history/export | type=clues/messages/rules + 同筛选，返回 CSV（UTF-8 BOM，≤5000 行） |

### 13.1 共用筛选（三个 tab 同一套）

| 参数 | 说明 |
|---|---|
| from_ms / to_ms | 毫秒时间戳（含端点）；from_ms > to_ms 返回 400 |
| area_id / cell_id | 监区 / 监室 ID；按线索/消息关联的犯人生效 |
| inmate_name | 犯人姓名模糊匹配（i.name ILIKE '%x%'） |
| levels / level | 等级多选：levels=1,2 或重复参数；兼容旧 level=1 |
| risk_dir / risk_dirs | 风险方向多选（七类 + none）；非法值 400 |
| status | 复核状态 all/pending/reviewed/closed（消息 tab 通过关联线索生效） |
| page / page_size | 默认 1 / 50，page_size 上限 500（仅 clues/messages） |

### 13.2 响应

- GET /api/history/clues：{items, total, page, page_size, summary, filters}；summary={total,l1,l2,l3,rule_hits}；item 字段：clue_id/ts/level/risk_dir/risk_label/area_*/cell_*/room/inmate_*/summary/source_version/rule_version/grade_status/review_status/review_status_label/reason/suggested_action/evidence[]；另透传 AI 展现字段 semantic/committee/ai_review/dialog_annotation/confidence/confidence_strength/reason_standard/reason_model（旧线索为 null，前端逐块降级）。source_version 取值：explain.standard_version（如 v2）／历史重跑（explain.regraded_at 或 regrade 标记，或有 explain 但无版本 / 新规则线索缺 explain）／旧 v1（无 explain、无复核状态）。旧线索 evidence 走兜底摘要，不崩。
- GET /api/history/messages：{items, total, page, page_size, summary, filters}；summary 与线索 tab 同口径（total/l1/l2/l3/rule_hits，另加 messages=消息总数）；item 字段：message_id/ts/source/text/level/clue_id/area_*/cell_*/room/inmate_*/device_sn/emotion/emotion_score/emotion_label/acoustic_tags/is_read。emotion_label 为三态（亢奋/低落/正常），未评估/旧标签按「正常」返回。
- GET /api/history/rules：{items, summary, total_hits, trend, trend_days, filters}；items[]：{key,label,block,count,ratio,last_ts,recent[],trend[]}；total_hits 与 summary.rule_hits 一致。规则清单固定 17 条：硬信号（factors.hard_signal 的 rule_id/matched 非空）、九类护栏（否定/引用/影视/梦境/假设/过去时/玩笑/第三人称/未遂）、封顶、兜底 L2、规则兜底（AI 不可用）、合并、场景门控、KWS-only、置信度不足（confidence_strength=low/unknown）；recent 最多 5 条线索样例，trend 近 30 天每日命中数。可选 rule=<key> 只看单条规则。
- GET /api/history/export：text/csv; charset=utf-8，内容以 UTF-8 BOM（FEFF）开头、CRLF 换行，Content-Disposition: attachment; filename="history_<type>_<YYYYmmdd_HHMMSS>.csv"。超过 5000 行返回 400 E_EXPORT_TOO_LARGE（提示缩小范围）；rules 导出可加 rule=<key> 只导单条规则。

### 13.3 错误码

| code | HTTP | 场景 |
|---|---|---|
| E_INVALID_PAYLOAD | 400 | 时间/分页/等级/风险方向/状态/导出 type 非法 |
| E_EXPORT_TOO_LARGE | 400 | 导出超过 5000 行 |
