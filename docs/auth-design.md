# 鉴权与账号体系设计（2026-11-28 设计稿）

> 本文 §1–§7 为 2026-11-28 的方案讨论，部分能力（短信、改密、账号增删改）未全部实现；当前实现以 §8 与 [portal-api.md](portal-api.md) §1 为准。

## 0. 现状

| 项 | 现状 | 风险 |
|---|---|---|
| 看板（8501） | 监听 0.0.0.0，**同局域网任何人可访问** | 高 |
| 中心 API（8080） | 读接口无鉴权；写接口仅限本机 | 中（读接口可被任意人看线索） |
| 边缘上报（/v1/events） | 无鉴权，靠 IP 白名单（192.168.1.0/24） | 中（同网段可伪造事件） |
| 手机端 | 推送用 device token（已存在 devices 表） | 无登录态 |

## 1. 角色与权限

| 能力 | root（系统管理员） | leader（带班领导） | officer（值班民警） |
|---|---|---|---|
| 登录看板 / App | ✅ | ✅ | ✅ |
| 查看线索 | 全部 | 全部 | **仅本监区/本岗位** |
| 复核线索 | ✅ | ✅ | ✅（限本监区） |
| 签收 L1 推送 | ✅ | ✅ | ✅ |
| 查看台账 / 审计 | ✅ | ✅ | ❌ |
| 规则 / 作息配置 | ✅ | 只读 | ❌ |
| 账号管理（增删改/重置密码/停用） | ✅ | ❌ | ❌ |
| 查看全部设备与注册手机 | ✅ | ❌ | ❌ |
| 导出数据 | ✅ | ✅（线索） | ❌ |

> 角色存 `users.role`，权限判断集中在 `app/auth.py` 的 `ROLE_PERMISSIONS`，不散落在接口里。

## 2. 账号数据模型（users 表）

```sql
CREATE TABLE users (
    user_id      TEXT PRIMARY KEY,        -- U-000001
    police_id    TEXT UNIQUE NOT NULL,    -- 警号（登录名）
    name         TEXT NOT NULL,
    phone        TEXT,                    -- 绑定手机（首次登录校验）
    role         TEXT NOT NULL,           -- root | leader | officer
    room_scope   TEXT,                    -- officer 的监区范围，如 cell-07
    password_hash TEXT NOT NULL,          -- scrypt(salt+hash)
    must_change  INTEGER DEFAULT 1,       -- 首次登录必须改密
    status       INTEGER DEFAULT 1,       -- 1 启用 / 0 停用
    last_login_at INTEGER,
    created_at   INTEGER NOT NULL
);
```

配套：`login_audit`（登录成功/失败/改密/账号变更）、`devices` 增加 `user_id` 关联（手机与账号绑定）。

## 3. 登录与首次绑定流程

### 3.1 现在能做的（不依赖短信）

```text
root 建账号（警号+姓名+角色+手机号）
   ↓ 生成一次性激活码（6 位，24 小时有效，仅 root 可见/导出）
用户首次登录：警号 + 激活码 → 强制改密 → 正常登录
   ↓
App 首次登录：同样走激活码 + 改密，之后存 token 正常登录
```

### 3.2 你要的短信方案（可以，但有外部条件）

```text
root 建账号（警号 + 手机号）
   ↓ 用户输入警号 → 系统向该手机号发 6 位验证码
用户输入验证码 → 改密 → 登录
```

| 环节 | 难度 | 说明 |
|---|---|---|
| 代码实现 | **低** | `SmsSender` 接口 + 阿里云/腾讯云 SDK，约 0.5 天 |
| 真实短信通道 | **中** | 需企业账号、签名与模板审核（1–3 天）、按条计费 |
| 网络 | 低 | 中心可上外网（实测 ModelScope 9.5 MB/s），不是瓶颈 |
| **合规/环境** | **高** | 监所通常不允许外网短信；更稳的是**内网短信网关**或 root 发激活码 |
| 对接警务数据库手机号 | **高** | 需公安内网接口，属集成项目；demo 用「警号-手机号白名单 CSV 导入」替代 |

**建议**：架构上做 `SmsProvider` 抽象（mock / aliyun / 内网网关），先用 **root 激活码**跑通全流程，短信通道等环境和账号到位再插。

## 4. 接口设计

| 接口 | 方法 | 权限 | 用途 |
|---|---|---|---|
| `/v1/auth/login` | POST | 公开 | 警号+密码/激活码 → JWT |
| `/v1/auth/request-code` | POST | 公开（限流） | 发验证码（当前 mock） |
| `/v1/auth/change-password` | POST | 已登录 | 首次/定期改密 |
| `/v1/auth/me` | GET | 已登录 | 当前用户与权限 |
| `/v1/users` | GET/POST | root | 账号列表/创建 |
| `/v1/users/{id}` | PATCH/DELETE | root | 改角色/停用/重置密码 |
| `/v1/users/{id}/devices` | GET | root | 查看该账号绑定的手机 |
| `/v1/audit/login` | GET | root/leader | 登录审计 |

认证方式：JWT（HS256，`WSCF_JWT_SECRET` 环境变量），有效期 8 小时，App 用刷新 token。

## 5. 必须一起解决的三件事

1. **边缘上报不能断**：给边缘盒发服务 token（`X-Service-Token`），或保留 IP 白名单 + 共享密钥；否则加鉴权后边缘上报会被拒。
2. **HTTPS**：现在是 HTTP，密码明文过网。至少内网自签证书 + App 证书校验；否则短信/密码都白搭。
3. **看板登录**：8501 后台与 8502 大屏由 portal 鉴权/免登录策略控制；后台登录 JWT 存浏览器本地，按角色隐藏页面。

## 6. 工作量评估

| 阶段 | 内容 | 估时 | 依赖 |
|---|---|---|---|
| P1 | users 表 + 密码哈希 + JWT + 登录/改密 + 角色中间件 | 1 天 | 无 |
| P2 | 看板登录页 + 按角色显示 + 账号管理页 | 1 天 | P1 |
| P3 | 边缘服务 token + 审计日志 + 限流锁定 | 0.5 天 | P1 |
| P4 | App 登录/改密/存 token + 设备绑定 | 1 天 | P1 |
| P5 | 短信通道（mock→真实 provider） | 0.5 天 + 审核 | P1 + 通道 |
| P6 | 警号-手机号白名单导入/对接警务库 | 0.5 天（CSV）/ 集成项目（真实对接） | P5 |

**结论**：账号、角色、登录、看板门禁、App 同步 → **约 3 天可落地**；短信验证码是**外部条件问题**，不是技术难点。

## 7. 安全红线

- 密码用 scrypt/bcrypt 加盐哈希，不存明文；
- 登录失败 5 次锁定 10 分钟；
- 所有账号变更写审计（谁、何时、改了什么）；
- 停用账号立即踢下线（token 版本号/黑名单）；
- 密码不得在日志、URL、前端明文出现。
## 8. 已实现：最小可用版（2026-11-28）

按「不做注册、不做短信、不做改密」的原则落地，只保留登录与角色区分。

### 8.1 内置账号（数据库初始化时写入）

| 警号 | 姓名 | 角色 | 密码 | 权限 |
|---|---|---|---|---|
| `900001` | 系统管理员 | root | `123456` | 全部（含账号管理） |
| `900002` | 带班领导 | leader | `123456` | 线索/复核/台账/规则只读/签收 |
| `900003` | 值班民警 | officer | `123456` | 线索/复核/签收（无台账、无规则、无账号） |

> ⚠️ 密码统一 123456 仅用于演示；上线前必须修改（改密功能暂未实现）。
> 密码以 scrypt 加盐哈希存库，不存明文。

### 8.2 接口

| 接口 | 方法 | 权限 | 说明 |
|---|---|---|---|
| `/v1/auth/login` | POST | 公开 | 警号+密码 → JWT（8 小时） |
| `/v1/auth/me` | GET | 登录 | 当前账号 |
| `/v1/users` | GET | root | 账号列表 |

其余接口由中间件按角色拦截：未登录 401、越权 403。
公开路径：`/v1/health`、`/v1/events`、`/v1/ingest`（边缘上报）、`/v1/auth/login`、`/docs`。

### 8.3 看板

| 角色 | 8501 后台可见能力 |
|---|---|
| root | 全部管理页（模型/声线基准/黑话注入/狱警/监区/监室/犯人/设备） |
| leader | 管理页写操作受限（与 root 同级或只读，见 portal-api.md §11） |
| officer | 只读/不能写管理数据 |

当前页面不是旧 Streamlit 标签页；8502 大屏免登录、只读。

### 8.4 测试

```
scripts/test_auth.py        # 14 条：登录/错误密码/越权/账号列表
scripts/test_console_apptest.py  # 旧 Streamlit 看板无头测试（看板已停用，脚本保留）
bash scripts/test_all.sh    # 通过 8 / 失败 0 / 跳过 1
```

### 8.5 仍未做（按需再上）

| 项 | 说明 |
|---|---|
| HTTPS | 当前仍是 HTTP，密码明文过网；上线前必须解决 |
| 改密 | 密码固定 123456，暂不能自助修改 |
| 边缘服务鉴权 | `/v1/events` 仍公开（靠 IP 白名单）；可改为 `X-Service-Token` |
| 服务令牌 | 默认 `wscf-service-local`，生产用 `WSCF_SERVICE_TOKEN` 环境变量覆盖 |
| 登录限流 | 未做失败次数锁定 |
| 手机端登录 | App 复用 `/v1/auth/login`，待客户端接入 |
## 9. App（Android）登录页（2026-11-28）

| 项 | 实现 |
|---|---|
| 启动页 | `LoginActivity`：服务器地址 + 警号 + 密码 |
| 登录接口 | `POST /v1/auth/login`，JWT 存本地 SharedPreferences |
| 主页面 | `MainActivity`：必须已登录；顶部显示账号并提供退出登录 |
| 鉴权头 | 设备注册 / 签收 / 补拉统一带 `Authorization: Bearer <JWT>` |
| 未登录 | 自动退回登录页 |

账号与看板共用同一套（3 个内置账号，密码 123456）。

> 未做：token 刷新、生物识别、EncryptedSharedPreferences（演示阶段明文存）。

> **2026-11-30 演示版变更**：APK 已去掉登录页，改为"单身份 App"——固定使用 `staff_id=900003`（值班民警 / duty_officer），
> REST 统一走 `X-Service-Token` 旁路（见 §8 服务令牌），WS 仍用设备令牌；页面只显示一张身份卡，只保留"收通知 + 签收"。
> 原因：登录示例账号 900001 属 `command_center`，而 L1 只投 `duty_officer`，导致手机在线却永远收不到 L1。
> 正式版仍需恢复登录/多身份（本文 §9 的设计保留，届时把固定身份改成登录后解析 `staff_id` 即可）。
## 10. 三个角色与推送体系打通（2026-11-28）

### 10.1 根因：两套角色互不相干

| | 登录账号 `users` | 推送 `staff` |
|---|---|---|
| 角色 | root / leader / officer | duty_officer / shift_leader / command_center / … |
| 用途 | 看板标签页 + API 权限 | L1/L2/L3 路由 + 签收 |
| 关联 | **无** | **无** |

### 10.2 修复

| 问题 | 修法 |
|---|---|
| 签收对不上人 | `users.staff_id` 关联 staff；JWT 带 staff_id；`/v1/push/{id}/ack` 用**登录身份**覆盖 staff_id |
| officer 仅本监区空头承诺 | `users.room_scope` 落地；`/v1/clues`、详情、复核都按 room/node 前缀过滤；越权 403 |
| 看板无签收入口 | 侧边栏新增「我的待签收」+ 一键签收（走登录身份） |
| 看板声光≠签收的误解 | L1 告警下增加说明：声光只是本地提示，签收以推送记录为准 |

### 10.3 账号与推送身份映射

| 登录账号 | staff_id | 推送角色 | 监区范围 |
|---|---|---|---|
| 900001 root | 900001 | command_center | 全部 |
| 900002 leader | 900002 | shift_leader | 全部 |
| 900003 officer | 900003 | duty_officer | **cell-07** |

### 10.4 验证（`scripts/test_auth.py`，20 条断言）

```
[PASS] officer 线索仅本监区
[PASS] leader 可看其他监区
[PASS] officer 登录态可签收 duty_officer 推送
鉴权测试全部通过
```

> 数据库 schema 升到 **v6**：users 增加 staff_id / room_scope；老库启动时自动回填并补 staff 行。
