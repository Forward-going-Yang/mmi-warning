# 监所管理 Portal · 前后端接口契约

状态：v1 定稿（2026-12-02）｜后端：`app/portal/`｜前端：`web/apps/admin`、`web/apps/screen`

## 0. 约定

| 项 | 约定 |
|---|---|
| Base URL | 同源 `/api`（生产：8501 后台 / 8502 大屏；开发：Vite 代理到 `127.0.0.1:9000`） |
| 编码 | JSON UTF-8；时间字段统一 **BIGINT 毫秒时间戳**（与现有 SQLite 约定一致） |
| 成功响应 | 直接返回业务对象（不再套 `{ok,data}`） |
| 错误响应 | `{"error":{"code":"E_XXX","message":"中文说明"}}`，HTTP 4xx/5xx |
| 鉴权 | `Authorization: Bearer <token>`；token 由 `POST /api/auth/login` 签发（HS256，复用现有 `app/auth.py` 与 `~/.config/wscf/jwt.secret`） |
| 公开接口 | `/api/health`、`/api/auth/login`、`/api/screen/*`（大屏免登录，仅内网） |
| 缓存 | `GET /api/screen/state` 带 `ETag`；请求带 `If-None-Match` 且内容未变时返回 `304`（无响应体） |
| 演示模式 | `WSCF_PORTAL_DEV=1` 且 SQLite 不可用时，登录接受 `900001/123456`（root）、`900002/123456`（leader）、`900003/123456`（officer） |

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
    {"code":"emotion","name":"emotion2vec+ base","role":"声学情绪","location":"center","port":8080,"status":"online","detail":"CPU 推理","latency_ms":11},
    {"code":"vector","name":"bge-m3","role":"黑话向量检索","location":"center","port":8080,"status":"online","detail":"CPU 推理","latency_ms":11},
    {"code":"kws","name":"sherpa-onnx KWS","role":"关键词唤醒","location":"edge","port":8765,"status":"online","detail":"边缘盒在线","latency_ms":8},
    {"code":"aed","name":"PANNs CNN14","role":"声学事件","location":"edge","port":8765,"status":"online","detail":"边缘盒在线","latency_ms":8}
  ]
}
```
- 前 4 个模型状态取 `WSCF_CENTER_API + /v1/health` 的 `flags`；后 2 个取 `WSCF_EDGE_API + /health` 是否可达。
- `status`: `online | degraded | offline | unknown`；探测失败不抛错，返回对应状态并在 `detail` 写原因。
- 结果缓存 3 秒，避免页面轮询压垮 center-api。
- `gpu` 用 `nvidia-smi --query-gpu=name,memory.total,memory.used,utilization.gpu --format=csv,noheader,nounits`，2 秒超时，失败返回 null。

## 3. 狱警管理

### GET /api/staff?q=&area_id=（需登录）
响应：`{"items":[StaffBrief],"total":4}`
`StaffBrief`：`{staff_id, police_no, name, gender, rank, role, phone, status, joined_at, areas:[{area_id,code,name}], inmate_count, device_count, online_device_count}`

### GET /api/staff/{staff_id}（需登录）
响应：`StaffDetail` = `StaffBrief` + `areas: [{area_id, code, name, inmates: InmateWithDevices[], devices: DeviceBrief[]}]`
（用于「狱警 → 监区 → 犯人 → 设备」逐级下钻；其中 devicess 是该监区未绑定到具体犯人的设备，通常为空数组）

## 4. 监区管理

### GET /api/areas（需登录）
响应：`{"items":[AreaBrief]}`
`AreaBrief`：`{area_id, code, name, building, floor, capacity, description, inmate_count, device_count, online_device_count, staff_count, unread_count, l1_count}`

### GET /api/areas/{area_id}（需登录）
响应：`AreaDetail`：`{area: AreaBrief, staff: StaffBrief[], inmates: InmateWithDevices[], devices: DeviceWithInmate[]}`

## 5. 犯人管理

### GET /api/inmates?q=&area_id=（需登录）
响应：`{"items":[InmateWithDevices],"total":6}`
`InmateWithDevices`：`{inmate_id, inmate_no, name, gender, area_id, area_name, area_code, room, bed, crime, sentence_start, sentence_end, risk_level, status, devices: DeviceBrief[], message_count, unread_count, last_message_at, last_level}`

> 2026-12-03 起：普通转写消息的 `level` 为 `null`（正常/白字，不显示级别徽标）；只有偏离转写为 `level=3`（绿色），关键词/线索消息仍为 1/2/3。
（`sentence_start/end` 为 `YYYY-MM-DD` 字符串）

### GET /api/inmates/options（需登录）
设备改绑下拉用：`{"items":[{"inmate_id":"P-001","inmate_no":"2024001","name":"张某某","area_name":"一监区"}]}`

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
（设备 ↔ 基线 1:1；key = `node_id`，缺省回退 IP；文件在 `sy_data/emotion_baselines/`）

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

## 7. 大屏（免登录）

### GET /api/screen/state?inmate_id=&limit=60
- `inmate_id` 可选：给了则 `messages` 只返回该犯人的消息；否则返回全部犯人最近消息混排。
- `limit` 默认 60（最大 200）。
- ETag：响应体 JSON 的 `sha1` 前 16 位，形如 `"abc123"`；未变化时 304。

```json
{
  "generated_at": 1796183985943,
  "inmate_id": "P-001",
  "inmates": [
    {
      "inmate_id": "P-001", "inmate_no": "2024001", "name": "张某某",
      "area_name": "一监区", "room": "07监室", "bed": "01床", "risk_level": "medium",
      "device": {"device_id":"DV-001","device_sn":"XIAO-S3-001","name":"07监室-01床 拾音终端","type":"microphone","model":"XIAO ESP32S3 Sense","node_id":"cell-07-bed-01","location":"07监室-01床","status":"online","online":true,"last_seen_at":1796183900000,"area_id":"A-01","inmate_id":"P-001"},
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
  "stats": {"l1": 5, "l2": 8, "l3": 20, "total": 33}
}
```
- `emotion_detail`（v10，2026-12-04）：情绪五分类倾向（`app.emotion_profile`）。无基线/旧数据为 `null`；
  大屏只在 `primary !== "平静"` 时显示「悲伤 99%」这类徽标，完整排名/依据/四维放悬浮提示。
- `stats`：最近 24 小时 `message` 按等级计数（大屏顶部/左栏汇总用）。
- `verdicts`：最近 30 条三级判断，**时间倒序（最新在上）**。

### POST /api/screen/read（公开）
请求：`{"inmate_id":"P-001"}`
响应：`{"ok":true,"updated":3}`（把该犯人未读消息置为已读；大屏点击犯人时调用）

## 8. 健康检查

### GET /api/health（公开）
响应：`{"ok":true,"db":true,"sqlite":true,"version":"0.1.0","ts":1796183985943}`

## 9. 数据库

Schema：`app/portal/sql/schema.sql`；演示数据：`app/portal/sql/seed.sql`。

表关系：

```
prison_area 1─N inmate 1─N device
     │                    │
staff N─M prison_area     └─N message
inmate 1─N message
verdict（线索镜像）N─1 inmate / device
slang、model_service、ingest_state、audit_log
```

## 10. 环境变量（`config/portal.env`，已 gitignore）

```
WSCF_PORTAL_DSN=postgresql://wscf:***@127.0.0.1:5432/wscf_portal   # PG 在 .156
WSCF_CENTER_API=http://192.168.1.142:8080                            # wscf-api 判断机
WSCF_EDGE_API=http://127.0.0.1:8765                                  # 边缘与 portal 同机 .156
WSCF_SQLITE_PATH=/home/xb/wscf/data/wscf.db                          # 过渡写库，P4 移除
WSCF_PORTAL_MODE=admin|screen      # systemd 单元里设置
WSCF_PORTAL_WEB_DIST=/home/wscf/wscf/web-dist/admin
```

## 11. 管理端 CRUD（v2，2026-12-02）

> 设备与犯人 **1:1**：一台设备最多绑一名犯人，一名犯人最多绑一台设备。
> 设备统一为拾音终端（`type='microphone'`），`ip_address` 为固定 IP；新建/改 IP 时后端自动令 `node_id = ip_address`（现场节点以 IP 作为音频包标识）。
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

请求体：`{inmate_no, name, gender?, birth_date?, crime?, sentence_start?, sentence_end?, area_id?, room?, bed?, risk_level?, status?}`；`inmate_no` 唯一、`name` 必填。日期为 `YYYY-MM-DD`。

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
  "area_id": "A-01",
  "inmate_id": "P-002",
  "location": "02监室-01床",
  "model": "XIAO ESP32S3 Sense"
}
```

- `ip_address`：必填，IPv4 格式；同一时间不能重复（软删的不算）。
- `node_id`：后端自动 = `ip_address`（现场节点以 IP 作为音频包标识）。
- `device_sn`：必填且唯一（软删的不算）。
- `inmate_id`：可选；绑定冲突（该犯人已有设备 / 设备已绑他人）返回 409 `E_BINDING_CONFLICT`。
- `area_id` 缺省时按犯人所在监区填充。
- 响应：`DeviceWithInmate`（含 `ip_address`）。

### 11.5 列表与详情

- 所有列表默认过滤 `deleted_at IS NULL`；`GET /api/devices` 额外返回 `ip_address`。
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
