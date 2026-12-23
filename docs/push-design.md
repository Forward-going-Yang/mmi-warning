# 分级推送与安卓端设计

状态：**已实现（后端 + 安卓端）** | 版本：1.1 | 更新：2026-11-26 | 责任人：研发组

目标：线索按级别推送给不同岗位的人，局域网内可达，工作人员用安卓 App 接收并签收。

相关文档：[capability-boundary.md](capability-boundary.md) · [api-contract.md](api-contract.md) · [architecture.md](architecture.md)

## 1. 硬约束（决定了技术选型）

| 约束 | 后果 |
|---|---|
| 内网离线，不能出公网 | **FCM、Web Push 全部排除**（Android 上的 Web Push 也要经 Google 的 FCM 转发） |
| 必须后台可达 | App 退到后台仍要收到；纯 HTTP 轮询不可靠且费电 |
| 局域网延迟要低 | L1 线索要秒级到人 |
| 要有签收 | 推了没人管等于没推，必须能确认谁接的 |

## 2. 传输方案选型

| 方案 | 离线可用 | 后台可靠 | 需新组件 | 结论 |
|---|---|---|---|---|
| FCM | ❌ 必须外网 | ✅ | 无 | **不可用** |
| Web Push (VAPID) | ❌ Android 走 FCM | ⚠️ | 无 | **不可用** |
| **WebSocket（应用内）** | ✅ | ✅ 前台服务保活 | **无**（FastAPI 自带） | **首选** |
| MQTT + Mosquitto | ✅ | ✅ | 需部署 broker | 备选，节点多时再上 |
| SSE | ✅ | ⚠️ 难保活 | 无 | 备选 |

选 **WebSocket**：复用现有 `wscf-api`，不引入新组件，一条长连接双向通信（服务端推、客户端 ack）。

```
中心 wscf-api  --WebSocket(局域网 TCP)-->  安卓 App 前台服务  -->  系统通知（响铃/震动/横幅）
     |                                          |
     |<------------- ack（签收/忽略）------------|
```

## 3. 角色定义（已确认 2026-11-26）

系统固定 5 个角色，新增岗位通过 `staff` 表的 `role` 字段扩展，不改代码。

| 角色代码 | 中文名 | 职责 | 接收范围 |
|---|---|---|---|
| `duty_officer` | 值班民警 | 一线值守，首接处置 | **L1 强提醒 + L2 静默** |
| `shift_leader` | 带班领导 | 班组负责人，升级第一站 | **L1 强提醒**（与值班民警同时收到） |
| `command_center` | 指挥中心 | 总值班调度，升级末端 | 仅**升级到达**时接收 |
| `medical` | 医护岗 | 身心风险 | 专项：仅体征异常且无语音时接收（传感器已删除，当前不会触发） |
| `maintenance` | 设备维护岗 | 设备故障 | 专项：`tamper` 事件时接收（传感器已删除，当前不会触发） |

> 每个角色可以有多个 `staff` 记录（一班多人）；按 `on_duty` 过滤，只推当班人员。

## 4. 分级路由矩阵（已确认，可配置覆盖）

| 线索级别 | 推送对象 | 推送方式 | 是否需要签收 | 未签收升级 |
|---|---|---|---|---|
| **L1** | 值班民警 `duty_officer` + 带班领导 `shift_leader` | 强提醒：横幅 + 响铃 + 震动 + 常驻通知 | **必须** | 60 秒 → 带班领导；再 120 秒 → 指挥中心 `command_center` |
| **L2** | 值班民警 `duty_officer` | 静默：仅列表 + 角标，不响铃 | 可选 | 不升级 |
| **L3** | 无人 | 只在看板统计 | — | — |

### 专项路由（按线索属性覆盖默认对象）

| 条件 | 追加对象 | 理由 |
|---|---|---|
| `evidence` 含防拆（tamper） | 设备维护岗 | 代码保留该分支；防拆证据已随传感器删除，当前不产生 |
| 体征异常但无语音 | 医护岗 | 代码保留该分支；体征证据已随传感器删除，当前不产生 |
| 同一节点 5 分钟内 L1 ≥ 3 条 | 带班领导（强制） | 疑似群体事件 |

### 在岗判定

只推给 `on_duty = true` 的人；无人在岗时降级推给角色组长，并记录 `no_one_on_duty` 告警。

## 5. 签收与升级（推送的价值在这一环）

```
L1 产生 --> 推给当班民警(A) + 带班领导(B)
   A 在 60 秒内 ack      --> 结束，记 ack_by/ack_ts
   A 超时未 ack          --> 升级：再推 B（强提醒），标记 escalated
   A、B 都 180 秒未 ack  --> 升级指挥中心 + 看板红屏常驻
```

| 状态 | 含义 |
|---|---|
| `pending` | 已推送未签收 |
| `acked` | 已签收（含签收人、时间、备注） |
| `escalated` | 已升级 |
| `expired` | 无人签收，已过升级链末端 |

## 6. 数据模型

> 下表为设计示意；PostgreSQL 权威 DDL 见 [scripts/pg/schema_core.sql](../scripts/pg/schema_core.sql)，类型口径见 [data-model.md](data-model.md)。

```sql
-- 人员与角色
CREATE TABLE IF NOT EXISTS staff (
  staff_id   TEXT PRIMARY KEY,
  name       TEXT NOT NULL,
  role       TEXT NOT NULL,          -- duty_officer / shift_leader / command_center / medical / maintenance
  phone      TEXT,
  on_duty    INTEGER NOT NULL DEFAULT 1,
  created_at INTEGER NOT NULL
);

-- 设备与推送令牌
CREATE TABLE IF NOT EXISTS devices (
  device_id  TEXT PRIMARY KEY,
  staff_id   TEXT NOT NULL REFERENCES staff(staff_id),
  platform   TEXT NOT NULL,          -- android / web
  token      TEXT NOT NULL UNIQUE,   -- App 注册后拿到，WS 连接时携带
  last_seen  INTEGER,
  created_at INTEGER NOT NULL
);

-- 推送记录
CREATE TABLE IF NOT EXISTS pushes (
  push_id    TEXT PRIMARY KEY,
  clue_id    TEXT NOT NULL,
  level      INTEGER NOT NULL,
  target     TEXT NOT NULL,          -- 角色或 staff_id
  status     TEXT NOT NULL,          -- pending / acked / escalated / expired
  payload    TEXT NOT NULL,          -- 推送内容 JSON
  created_at INTEGER NOT NULL,
  acked_at   INTEGER,
  acked_by   TEXT,
  escalated  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_pushes_status ON pushes(status, level, created_at);

-- 签收记录
CREATE TABLE IF NOT EXISTS acks (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  push_id    TEXT NOT NULL,
  staff_id   TEXT NOT NULL,
  action     TEXT NOT NULL,          -- accept / dismiss
  note       TEXT,
  ts         INTEGER NOT NULL
);
```

## 7. 接口契约

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/staff` | 新增/更新人员（角色、是否在岗） |
| GET | `/v1/staff` | 人员列表与在岗状态 |
| POST | `/v1/devices/register` | App 注册设备，返回 `token` |
| GET | `/v1/push/stream?token=` | **WebSocket**：长连接，服务端推线索 |
| POST | `/v1/push/{push_id}/ack` | 签收/忽略，body `{staff_id, action, note}` |
| GET | `/v1/push/pending?staff_id=` | 拉取未签收（重连补偿） |
| GET | `/v1/push/stats` | 各角色待签收数、升级数 |

### 推送消息结构

```json
{
  "type": "clue.push",
  "push_id": "P-000123",
  "level": 1,
  "need_ack": true,
  "clue": {
    "clue_id": "C-000046",
    "risk_dir": "assault",
    "confidence": "high",
    "room": "cell-07",
    "node_id": "cell-07-bed-01",
    "ts": 1795603219000,
    "summary": "疑似伤人风险，需立即复核",
    "evidence_brief": ["关键词「救命」", "整句转写：「救命啊，别打了…」"]
  },
  "ack_deadline_ms": 60000
}
```

## 8. 安卓端设计

| 项 | 选型 | 说明 |
|---|---|---|
| 语言 | Kotlin | 官方推荐 |
| 最低版本 | Android 7.0（API 24） | 覆盖老设备 |
| 网络 | OkHttp WebSocket | 轻量、稳定、支持心跳 |
| 保活 | **前台服务**（常驻通知） | Android 8+ 后台限制下唯一可靠方式 |
| 通知 | NotificationChannel：L1 高优先级（横幅+响铃+震动），L2 默认优先级（静默） | |
| 签收 | 通知上直接放「签收 / 忽略」按钮（Notification Action） | 不用打开 App |
| 重连 | 指数退避 + 心跳 30 秒 + 断线补偿拉 `/v1/push/pending` | |
| 配置 | 服务器地址 + 设备令牌，扫码或手输 | |
| 权限 | 通知、后台运行（厂商白名单引导） | 国产 ROM 需提示加白 |
| **人员登记** | App 内直接 `POST /v1/staff`，登记成功后自动回填 staff_id | 无需另开网页 |
| **语音播报** | L1 到达时 `TextToSpeech`（`Locale.CHINA`）朗读「一级告警。{风险方向}。位置：{room 或 node_id}。请立即确认。」；L2 不播；引擎缺失静默降级 | |
| **详情页** | `PushDetailActivity`：等级 / 置信度 / 风险方向 / 位置 / 时间 / 推送号 / 线索号 / 摘要 / 逐条证据 / 签收与忽略按钮 | 点通知直接进详情 |

## 9. 安全

| 项 | 措施 |
|---|---|
| 传输 | 局域网内；正式环境加 TLS（自签证书需 App 内置 CA） |
| 鉴权 | 设备注册拿到 `token`，WS 连接必须携带；令牌可吊销 |
| 白名单 | 只接受登记过的设备连接，未登记直接拒绝 |
| 审计 | 每次推送与签收落 `pushes`/`acks`，可追责 |
| 内容 | 推送只带线索摘要，不带原始音频 |

## 10. 实施阶段

| 阶段 | 内容 | 状态 |
|---|---|---|
| P1 后端 | 四张表 + 路由 + WS 推送 + ack + 升级定时器 | **已完成**：生产环境实跑 P-000008~P-000011，三级升级链 60/180/300 秒全部符合预期 |
| P2 安卓 | Kotlin App：注册、WS、前台服务、通知、签收 | **已完成**：APK 已构建（`dist/jingwutong-zhihuizhongxin-debug.apk`） |
| P2.5 增强 | App 内人员登记、L1 语音播报、推送详情页 | **已完成** |
| P3 联调 | 端到端：发音频 → 线索 → 推送到手机 → 点签收 → 状态变 acked | **待真机执行**（代码与接口已就绪，见 [boundary-test-plan.md](boundary-test-plan.md) C 段） |
| P4 增强 | MQTT 替换 WS、扫码配对、TLS、登记鉴权 | 未开始 |

## 11. 风险

| 风险 | 说明 | 缓解 |
|---|---|---|
| 国产 ROM 杀后台 | 前台服务也可能被清 | 引导加白名单；加心跳失败告警 |
| Wi-Fi 断开 | 手机离开覆盖区收不到 | 断线重连 + pending 补偿；关键岗位配有线终端 |
| 无人在岗 | 推了没人接 | 升级链 + `no_one_on_duty` 记录 |
| 令牌泄露 | 伪造设备接入 | 令牌可吊销 + 设备白名单 + 审计 |
