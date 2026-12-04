# 警务通指挥中心 · 安卓接收端（apps/android）

监狱/监所场景下的**线索接收 App**：连接中心 WebSocket 长连接，收到 L1/L2 线索后响铃/横幅提醒，并支持在通知栏直接「签收 / 忽略」。

相关文档：[分级推送与安卓端设计](../../docs/push-design.md) · [接口契约 §7](../../docs/push-design.md#7-接口契约) · [部署手册](../../docs/deployment.md)

---

## 1. 这个 App 做什么

| 能力 | 实现位置 | 说明 |
|---|---|---|
| 设备注册 | `MainActivity.kt` + `RegisterApi.kt` | 启动即用固定身份 `900003` 自动 POST /v1/devices/register 换 `token`，存进 ConfigStore |
| 唯一页面（无登录） | `MainActivity.kt` + `activity_main.xml` | 固定身份卡、连接状态、设备信息、通知权限、排障按钮；启动后全程零操作 |
| 鉴权 | `ApiClient.kt` | 所有 REST 请求统一带 `X-Service-Token: wscf-service-local` 走中心旁路，不需要 JWT |
| 推送详情页 | `PushDetailActivity.kt` + `activity_push_detail.xml` | 点通知进详情：等级/置信度/风险方向/位置/时间/编号/摘要/证据，底部签收·忽略 |
| L1 自动语音播报 | `PushService.kt`（TextToSpeech） | 只播 L1：「一级告警。{风险方向}。位置：{room 或 node_id}。请立即确认。」；L2/L3 不下发到手机（收到也只记日志），引擎缺失静默降级 |
| 长连接 | `PushService.kt` + `WsClient.kt` | 前台服务持有 WebSocket（/v1/push/stream?token=） |
| 断线重连 | `WsClient.kt` | 指数退避 1s / 2s / 4s / 8s / 16s / 30s（封顶 30 秒） |
| 心跳 | `WsClient.kt` + `PushService.kt` | 协议层 ping 30s + 应用层 {"type":"ping"} 30s；服务另有 30s 通知刷新心跳 |
| 不做历史补拉 | `PushService.kt` | 连上后**不**拉历史未签收、不补弹断线期间的消息；有消息才推，没有就不同步旧消息 |
| 只推 L1 | `NotificationHelper.kt` + `PushService.onPush()` | 只有 L1 弹通知：channel_l1 高优先级（横幅+响铃+震动+签收按钮）；L2/L3 只记日志，不弹通知、不播报；channel_l2 静默渠道仅供前台服务常驻通知复用 |
| 通知栏签收 | `AckReceiver.kt` + `AckApi.kt` | 不打开 App，直接 POST /v1/push/{push_id}/ack |
| 连接状态 | `PushState.kt` | 进程内状态对象，服务写、界面读（界面打开时立即回放） |

L3 线索按设计**不推手机**（只在看板与台账里统计）；L2 本版也不下发到手机。App 只处理 **level 1**，
收到 level != 1 的推送只打日志（`PushService.onPush()`），不弹通知、不播报、不加入本地列表。

> **应用名称：警务通指挥中心。**
>
> | 位置 | 当前值 | 说明 |
> |---|---|---|
> | `app/src/main/res/values/strings.xml` 的 `app_name` | 警务通指挥中心 | 已改为新名称，桌面图标名、通知栏「来自 …」的归属展示都取它；**保持该值，不要再改回旧名** |
> | `NotificationHelper.kt` 常驻通知的 `setContentTitle(...)` | 警务通指挥中心 | 已统一为新名称，常驻通知标题不再出现旧名 |
>
> 改完 `app_name` 需重新构建安装才生效。本次新增的 MainActivity / PushService 里没有硬编码应用名（状态文案与角色文案都不含应用名），README 已统一使用「警务通指挥中心」。

---

## 2. 环境要求

| 项 | 要求 | 说明 |
|---|---|---|
| Android Studio | Hedgehog 2023.1.1 及以上（推荐 Ladybug 2024.2+） | 需要支持 AGP 8.5.2 |
| JDK | **JDK 17** | Android Studio 自带 JBR 17 即可；系统 JDK 8/11 会直接在 Gradle 阶段报错。命令行构建时 `JAVA_HOME` 必须指向 17 |
| Gradle | 8.7（由 `gradle/wrapper` 自动下载） | 首次构建需联网拉 Gradle 与依赖 |
| Android SDK | Platform 34（Android 14）+ Build-Tools 34.0.0 | `compileSdk = 34` / `targetSdk = 34` |
| 最低系统 | Android 7.0（API 24） | `minSdk = 24` |
| 手机网络 | 与中心同一局域网（能访问中心 8080） | 演示环境为 http 明文，见 `network_security_config.xml` |
| 构建机 | 无需 Python/Node，纯 Gradle | 联调时才需要 `curl` / `python3` / `adb` |

**依赖情况（重要）**：本工程**不需要新增任何依赖**，`app/build.gradle.kts` 里已有的这 5 个足够：

| 依赖 | 版本 | 用途 |
|---|---|---|
| androidx.core:core-ktx | 1.13.1 | ContextCompat / NotificationCompat / ServiceCompat |
| androidx.appcompat:appcompat | 1.7.0 | AppCompatActivity |
| androidx.activity:activity-ktx | 1.9.0 | registerForActivityResult（通知权限申请） |
| com.google.android.material:material | 1.12.0 | Theme.Material3 主题 |
| com.squareup.okhttp3:okhttp | 4.12.0 | REST + WebSocket |

> 只有将来要做「定时轮询补偿 / 开机自启后可靠拉起」时才需要 WorkManager，届时在 `app/build.gradle.kts` 的 `dependencies` 里加一行：
> `implementation("androidx.work:work-runtime-ktx:2.9.1")`
> 当前实现**没有**引入它，也没有引入任何 build.gradle.kts 之外的库。

---

## 3. 打开与构建

### 3.1 Android Studio 打开

1. `File > Open`，选中 **`apps/android` 目录**（不是仓库根目录；仓库根没有 `settings.gradle.kts`）。
2. 等待 Gradle Sync。首次会下载 Gradle 8.7 与依赖，约 1~3 分钟。
3. 若提示 `SDK 34` 未安装：`SDK Manager > Android 14.0 (API 34)` 勾选安装，同时装 `Build-Tools 34.0.0`。
4. 若提示 JDK 版本不对：`File > Settings > Build, Execution, Deployment > Build Tools > Gradle > Gradle JDK`，选 Android Studio 自带的 **jbr-17**。

### 3.2 命令行构建（推荐给 CI / 无 GUI 环境）

```bash
cd apps/android

# Linux / macOS
./gradlew assembleDebug

# Windows
gradlew.bat assembleDebug
```

产物：**`apps/android/app/build/outputs/apk/debug/app-debug.apk`**

安装到手机（手机开 USB 调试）：

```bash
adb devices
adb install -r app/build/outputs/apk/debug/app-debug.apk
```

命令行构建常见问题：

| 现象 | 原因 / 处理 |
|---|---|
| `Unsupported class file major version 55/61` 之类 | 用的不是 JDK 17。`./gradlew -v` 确认 Java 版本；设 `JAVA_HOME` 指向 17 |
| `SDK location not found` | 在 `apps/android/local.properties` 写 `sdk.dir=/path/to/Android/Sdk`（该文件不要提交） |
| 依赖下载卡住 | 需要联网访问 `google()` 与 `mavenCentral()`；内网构建需配代理/镜像 |
| `Could not resolve com.android.tools.build:gradle:8.5.2` | Gradle 版本与 AGP 不匹配，确认 wrapper 是 8.7 |

> 工程没有开启 viewBinding / Compose / KSP，构建过程只有 Kotlin 编译 + 资源合并，失败基本都是环境问题。

---

## 4. 前置：中心必须已 seed 固定演示身份 900003（不登记注册一定失败）

`POST /v1/devices/register` 会校验 staff_id 是否存在，未登记直接返回 **400 未登记人员**。
本 App 固定使用 **staff_id=900003（duty_officer，在岗，姓名「演示值班员」）**，
即中心 seed 脚本写入的值班民警账号；L1 默认只投 duty_officer，换成别的身份永远收不到 L1。

### 4.1 一键写入 5 个角色占位人员

以下脚本命令都在**仓库根目录**（`WSCF/`）执行，不在 `apps/android/` 下执行。

```bash
# 在中心机或能访问中心的开发机执行
python3 scripts/seed_staff.py --url http://192.168.1.142:8080
python3 scripts/seed_staff.py --url http://192.168.1.142:8080 --list
```

### 4.2 或手工登记一个（curl）

```bash
curl -s -X POST http://192.168.1.142:8080/v1/staff -H 'Content-Type: application/json' -d '{"staff_id":"duty_01","name":"张值班","role":"duty_officer","on_duty":true}'
```

### 4.3 角色枚举（中心 role；App 固定使用 duty_officer）

| App 显示 | role 取值 | 设计路由（docs/push-design.md §3） |
|---|---|---|
| 值班民警 | `duty_officer` | L1 强提醒 + L2 静默，**L1 的默认签收人** |
| 带班领导 | `shift_leader` | L1 强提醒；值班民警 60 秒未签收时接收升级 |
| 指挥中心 | `command_center` | 升级链末端角色（保留；当前代码默认路由矩阵未直接投递） |
| 医护岗 | `medical` | 体征异常且无语音时追加投递 |
| 设备维护岗 | `maintenance` | evidence 含防拆（tamper）时追加投递 |

> 路由由**中心**按 `staff.role` 决定。单身份演示版 App 固定 `staff_id=900003`（duty_officer），
> 不再有角色下拉；排查「为什么这手机收不到 L1」时先核对中心该 staff 的 role 是否为 `duty_officer`、`on_duty` 是否为 1。

---

## 5. 安装后直接可用（无登录、零操作）

> 单身份演示版：**没有登录页，也没有人员登记 / 角色下拉 / 地址输入框**。
> 固定身份与中心地址写死在 `ConfigStore`（`DEMO_STAFF_ID=900003`、`DEFAULT_SERVER_URL`），
> REST 鉴权统一由 `ApiClient` 注入 `X-Service-Token: wscf-service-local`。

1. 手机安装并打开 **警务通指挥中心**（应用名，包名 `com.wscf.push`），桌面图标直接是唯一页面，无登录。
2. 启动流程（`MainActivity.onCreate`）：
   - `ConfigStore.adoptDemoIdentity()`：若本机 staffId 不是 900003、没有设备令牌、或没有本版身份标记
     （老版本以 900001 登录会留下旧 token），则立刻**清 token + 清 device_id**，把身份固定为 900003
     （值班民警 / 演示值班员 / 在岗）并强制重新注册；
   - 绑定视图，显示身份卡、连接状态、设备信息、通知权限；
   - Android 13+ 主动申请 `POST_NOTIFICATIONS`（拒绝后仍可用「开启通知」按钮去系统设置打开）；
   - 需要重注册时自动调 `POST /v1/devices/register`，body 为
     `{"staff_id":"900003","platform":"android","device_name":"Android Pixel 7"}`；
   - 注册成功保存 token -> 自动 `ACTION_START` 拉起 `PushService`（前台服务 + 常驻通知）；
   - 已注册则直接拉起服务。**全程用户不需要点任何按钮。**
3. 连接状态看界面「连接状态」一行，也会实时写进常驻通知：

| 状态文案 | 含义 |
|---|---|
| 未启动 | 服务还没被拉起 |
| 正在连接中心… | WsClient 正在握手 |
| 已连接中心，推送通道正常 | WS 已连上，可以收推送 |
| 第 N 次重连中（退避 1/2/4/8/16/30 秒）… | 断线重连中，N 为累计次数，连上后归零 |
| 正在第 N 次重新注册设备… | 收到 WS 4401 / HTTP 401 后自动用 900003 重注册（最多 3 次） |
| 设备令牌失效且自动重新注册失败… | 3 次自动重注册都失败，才提示人工排查 |

4. **排障按钮「重新注册并重连」**：清本地 token 与 device_id -> 用固定身份重新注册 -> 让服务用新 token 重连。
   换中心库 / 中心日志里 staff 不对 / 令牌失效时点它即可，不需要清 App 数据。
5. 演示环境是明文 HTTP（`usesCleartextTraffic="true"` + `network_security_config.xml` 放行内网）；生产换 HTTPS 时改 `ConfigStore.DEFAULT_SERVER_URL`。

---

## 6. 真机测试步骤（端到端：注入 L1 → 响铃 → 签收 → 查 stats）

### 6.0 网络连通性

（本节命令同样在仓库根目录执行；手机浏览器打开的是中心地址。）

```bash
# 手机浏览器打开，应返回 {"ok":true,"data":{...ready:true...}}
http://192.168.1.142:8080/v1/health

# 开发机自检
curl -s http://192.168.1.142:8080/v1/health
```

拿到的是 `E_CONN` / 超时，先解决 §9.1 的防火墙与网段问题，不要往下走。

### 6.1 登记人员（L1 要两个角色都登记）

```bash
python3 scripts/seed_staff.py --url http://192.168.1.142:8080
```

### 6.2 手机端注册并确认连接

按 §5 注册一台手机（例如 `duty_01` / `duty_officer`）。然后在中心确认设备已连上：

```bash
curl -s http://192.168.1.142:8080/v1/push/stats
# 关键字段：data.connections 应为 1；data.enabled 应为 true
```

### 6.3 注入一条 L1 线索

用样例集注入（ASSAULT / SUICIDE / KW_AE 都是 L1；**NORMAL / NOISE_BC 是 L3，不会推手机**）：

```bash
python3 scripts/ingest_demo.py --url http://192.168.1.142:8080 --category ASSAULT --limit 1 --delay 1
```

期望：返回里 `level == 1`；中心日志出现「推送投递 ... target=duty_officer,shift_leader」。

### 6.4 手机端应看到

- 状态栏弹出横幅，**响铃 + 震动**，锁屏也可见（channel_l1，IMPORTANCE_HIGH）；
- 通知标题形如 **【L1 紧急】伤人风险**，展开有线索号、置信度、证据摘要、推送单号、签收时限；
- 通知右侧有 **签收** 与 **忽略** 两个按钮；
- 常驻通知（服务通知）正文变成「收到 L1 紧急 推送 P-xxxx」。

### 6.5 点通知「签收」

- 直接点通知上的 **签收**（不用打开 App）；成功则通知消失。
- 手机后台会 `POST /v1/push/P-xxxx/ack`，body `{"staff_id":"duty_01","action":"accept"}`。
- 用 logcat 看：`adb logcat -s PushService WsClient AckReceiver NotificationHelper`。

### 6.6 回中心核对

```bash
# 待签收应减少、已签收应增加
curl -s http://192.168.1.142:8080/v1/push/stats

# 该人员的未签收列表应为空（App 签收后中心侧不再有 pending）
curl -s "http://192.168.1.142:8080/v1/push/pending?staff_id=duty_01"
```

| 验证点 | 期望 |
|---|---|
| `stats.data.pending` | 签收后不再增长/归零 |
| `stats.data.acked` | +1 |
| `stats.data.by_target.duty_officer.acked` | +1 |
| `/v1/push/pending?staff_id=duty_01` | `data.items == []`（或 count 0） |
| 中心 `acks` 表 | 多一条 `action=accept` 记录（可在看板/DB 查） |

### 6.7 L1 不签收，验证升级链（可选，约 3 分钟）

不做任何操作，等待：

1. 60 秒（`push.l1_ack_timeout_s`）后该推送 `status=escalated`，中心向 **带班领导** 追加投递一条（消息里带 `escalated:true`，App 仍按 L1 处理）；
2. 再过 120 秒（`push.escalate_timeout_s`）仍无人签收 → `status=expired`。

`curl -s http://192.168.1.142:8080/v1/push/stats` 里可以看到 `escalated` / `expired` 计数变化。

### 6.8 L2 不下发验证（可选）

```bash
python3 scripts/ingest_demo.py --url http://192.168.1.142:8080 --category SLANG --limit 1 --delay 1
```

期望：手机**完全无提示**——不弹通知、不响铃、不播报；`adb logcat -s PushService` 里能看到
`忽略非 L1 推送：level=2（L2 关注）push=P-xxxx`。手机端只处理 L1。

### 6.9 断线重连 + 不补拉验证（可选）

1. 手机开飞行模式 30 秒，再关掉；
2. 界面状态应出现「第 N 次重连中（退避 1/2/4/8/16/30 秒）…」，随后回到「已连接中心」；
3. **断线期间**中心注入一条 L1：重连后手机**不应**补弹/补播这条（App 不拉 /v1/push/pending，
   中心 `push.replay_on_connect` 也默认为 false），中心日志应出现「跳过历史未签收补发」；
4. 重连**之后**再注入一条 L1，手机应立即弹出并播报——证明实时推送链路仍然正常；
5. 也可以直接杀中心进程再拉起，观察退避间隔是否 1s→2s→4s→8s→16s→30s。

### 6.10 与模拟客户端对照（排障用）

```bash
# 用 Python 模拟同角色的安卓客户端，确认中心侧推送链路本身没问题
python3 scripts/push_test_client.py --url http://192.168.1.142:8080 --staff-id duty_02 --role duty_officer --wait 30
```

如果 Python 客户端能收到、手机收不到，问题就在手机侧（权限 / 后台 / token），不在中心。

---

## 7. 连接、心跳与重连行为（实机观察对照）

| 行为 | 参数 | 在哪实现 |
|---|---|---|
| WS 地址 | `ws://<中心>/v1/push/stream?token=<token>`（https 自动变 wss） | `WsClient.buildStreamUrl()` |
| 协议层心跳 | OkHttp `pingInterval` 30 秒 | `WsClient` 构造函数 |
| 应用层心跳 | 每 30 秒发 `{"type":"ping","ts":...}`（中心 WS 循环会忽略） | `WsClient.startHeartbeat()` + `PushService` 30 秒通知刷新 |
| 重连退避 | 1 / 2 / 4 / 8 / 16 / 30 秒，封顶 30 秒，连上后归零 | `WsClient.backoffSeconds()` |
| 令牌失效 | 服务端 close(4401) 或 HTTP 401 → 不再重连，弹「请重新注册」并清本地 token | `WsClient.handleTokenInvalid()` → `PushService.onTokenInvalid` |
| 连上后的行为 | 只更新状态与常驻通知，**不**拉 /v1/push/pending、不补弹历史 | `PushService.onConnected()`（已无 fetchPending 调用） |
| 服务被杀 | START_STICKY 重建；重建时 intent 为 null 也会重新连 | `PushService.onStartCommand()` |

---

## 8. 权限与保活

### 8.1 必需权限（AndroidManifest.xml 已声明）

| 权限 | 用途 |
|---|---|
| INTERNET / ACCESS_NETWORK_STATE | 连中心 |
| POST_NOTIFICATIONS | Android 13+ 通知（不授予＝收不到任何告警） |
| FOREGROUND_SERVICE | Android 8+ 前台服务 |
| FOREGROUND_SERVICE_DATA_SYNC | Android 14+ 前台服务类型（`foregroundServiceType="dataSync"`） |
| VIBRATE | L1 震动 |

### 8.2 国产 ROM 必做设置（否则前台服务照样被清）

1. 应用信息 → **自启动 / 允许后台活动** 打开；
2. 电池 → **不限制 / 允许后台高耗电**（小米「省电策略：无限制」、华为「应用启动管理：手动管理 + 全部允许」、OPPO/vivo「允许后台运行」）；
3. 通知设置里 `channel_l1` 要允许横幅、响铃、锁屏显示；`channel_l2` 静音是设计如此；
4. 不要用「强行停止」杀 App——强行停止后系统会禁止后台启动，必须重新打开 App 一次。

> 本版本**没有**注册开机自启（`BOOT_COMPLETED`）接收器；手机重启后需要手动打开一次 App。
> 如果现场需要重启即恢复，后续可加一个只负责 `ACTION_START` 的接收器（需要时再排期）。

---

## 9. 常见问题

### 9.1 连不上中心（注册失败：Failed to connect / 超时）

1. **同网段确认**：手机 Wi-Fi 与中心同一网段（例如都是 192.168.1.x），手机浏览器打开 `http://192.168.1.142:8080/v1/health` 应能看到 JSON。
2. **8080 防火墙**（最常见）：

```bash
# 中心机上执行（Ubuntu/Debian）
sudo ufw status
sudo ufw allow 8080/tcp

# CentOS/RHEL
sudo firewall-cmd --add-port=8080/tcp --permanent && sudo firewall-cmd --reload

# 检查是否有进程真的在监听 8080（应为 0.0.0.0）
ss -lntp | grep 8080
```

3. 中心若在云主机/虚拟机上，还要放行**安全组**；且服务要监听 `0.0.0.0`（`config.yaml` 的 `server.host`）。
4. 地址填错（多了 `/v1`、少了端口）、HTTPS 证书问题：先用手机浏览器把地址打通，再回到 App 填。
5. 注意：App 走的是**局域网直连**，不需要也不支持科学上网/VPN；开了 VPN 可能路由到外网导致连不上，测试时关掉。

### 9.2 注册成功但收不到通知 / L1 不响

按顺序排查：

1. **通知权限**：界面「通知权限」应为「已开启」。Android 13+ 必须授予 POST_NOTIFICATIONS；未授予时前台服务仍在跑，但通知全部静默丢弃。
2. **通知渠道被关**：系统设置 → 通知 → 警务通指挥中心 → `channel_l1` 必须允许横幅/响铃；如果之前调试改成静音，卸载重装可重置渠道（渠道属性一旦创建由系统持久化，代码改不动）。
3. **勿扰模式 / 静音**：L1 走通知音量，勿扰模式会拦截；演示时关勿扰、音量调大。
4. **厂商后台限制**：见 §8.2；判断方法：锁屏 5 分钟后注入一条 L1，若收不到但亮屏时能收到，基本就是后台被限。
5. **角色不匹配**：L1 只推 `duty_officer` 与 `shift_leader`。手机登记成 `medical` 就不会收到伤人风险的 L1（专项路由除外）。
6. **staff_id 不在岗**：中心只推 `on_duty=true` 的人，`seed_staff.py --off-duty` 写的数据收不到。
7. **线索级别是 L3**：NORMAL / NOISE_BC 样例只统计不推送，换成 `--category ASSAULT`。
8. **推送开关**：`GET /v1/push/stats` 里 `data.enabled` 必须为 `true`（`config.yaml` 的 `push.enabled`）。
9. **确认手机上连的是哪个 token**：界面令牌是打码的，可在中心 `devices` 表按 staff_id 查最新 device 与 token。

### 9.3 token 失效 / 需要重新注册

现象：logcat 里 `WsClient: 设备令牌已失效（WS 关闭码 4401）` 或 `HTTP 401`。

原因：中心库被重建、设备记录被删、或者换了中心服务器（地址变了但 token 还是旧中心的）。

处理（2026-11-30 起自动）：

1. 服务收到 4401/401 会清本地 token，**自动用固定身份 900003 重新注册并重连**，最多 3 次（退避 3s/6s/9s）；
2. 界面上会出现「正在第 N 次重新注册设备…」，成功后回到「已连接中心，推送通道正常」，无需人工操作；
3. 3 次都失败才会发「设备令牌失效，请重新注册」通知；此时确认中心是否在线，再点 App 内 **重新注册并重连**；
4. 仍失败可 `adb logcat -s WsClient PushService` 看握手细节；想彻底重来就清除 App 数据（等价于卸载重装）。

### 9.4 通知点「签收」提示失败

| 提示 | 原因 |
|---|---|
| 签收失败：HTTP 404 推送不存在 | 中心没有这条 push（库重建/已过期），可忽略 |
| 签收失败：HTTP 400 未登记人员 | 中心 staff 表没有该 staff_id，先登记 |
| 签收失败：网络异常 | 手机此刻不在局域网/中心没起，恢复后点通知上的「签收」重试（原 L1 通知会保留） |

### 9.5 构建/运行期异常

| 现象 | 处理 |
|---|---|
| Android 14 + 启动服务崩溃 `MissingForegroundServiceTypeException` | manifest 里 `<service android:name=".PushService">` 必须有 `android:foregroundServiceType="dataSync"`（当前已声明，若被误删请补回） |
| Android 12+ `ForegroundServiceStartNotAllowedException` | 从 App 界面点启动（前台状态）；不要在广播/后台里启动前台服务 |
| `startForeground` 后通知不显示 | 通知权限未授予；服务本身仍在跑，授予后重新启动一次 |
| 状态一直是「正在连接中心…」且 logcat 有 `WS 连接失败：http=403` | token 校验失败（中心用 403 表示 token 无效），重新注册 |

---

## 10. 与后端接口字段对应表

### 10.1 注册设备 `POST /v1/devices/register`（RegisterApi.kt）

| 接口字段 | 方向 | 类型/示例 | Android 端对应 | 说明 |
|---|---|---|---|---|
| staff_id | 请求 | `duty_01` | `MainActivity.et_staff_id` → `ConfigStore.staffId` | 必须已在 /v1/staff 登记 |
| platform | 请求 | `android`（固定） | `RegisterApi.register()` 写死 | 中心枚举 android/web |
| device_name | 请求 | `Android Pixel 7` | `RegisterApi.defaultDeviceName()`（Build.MODEL） | 排障时能在中心认设备 |
| device_id | 响应 | `D-xxxxxxxxxxxx` | `ConfigStore.deviceId` | 界面「设备 ID：」后展示 |
| staff_id | 响应 | `duty_01` | `ConfigStore.staffId` | 中心回显 |
| token | 响应 | 64 位 hex | `ConfigStore.token`（WS 与签收共用） | **必填**，缺失视为注册失败 |
| last_seen / created_at / platform | 响应 | 毫秒时间戳等 | 未使用 | 仅中心侧统计 |

### 10.2 WebSocket 推送 `GET /v1/push/stream?token=`（WsClient.kt / PushMessage.kt）

| 消息字段 | 类型/示例 | Android 端对应 | 说明 |
|---|---|---|---|
| type | `clue.push` | `PushMessage.type` | 其它类型（ping/pong）忽略 |
| push_id | `P-000123` | `PushMessage.pushId`（通知 id 用其 hashCode） | 缺失则整条丢弃 |
| level | 1 / 2 | `PushMessage.level` | 1 → channel_l1，其余 → channel_l2 |
| need_ack | true/false | `PushMessage.needAck` | true 才显示「签收/忽略」按钮 |
| ack_deadline_ms | 60000 | `PushMessage.ackDeadlineMs` | 缺省 L1 补 60 秒，L2 为 0 |
| clue.clue_id | `C-000046` | `PushMessage.clueId` | 通知里展示 |
| clue.risk_dir | `assault` | `PushMessage.riskDir`（riskDirLabel()） | 转中文「伤人风险」 |
| clue.confidence | `high` | `PushMessage.confidence`（confidenceLabel()） | 高/中/低置信 |
| clue.room | `cell-07` | `PushMessage.room` | 位置 |
| clue.ts | 毫秒时间戳 | `PushMessage.ts` | 通知 setWhen 用它 |
| clue.summary | 文本 | `PushMessage.summary` | 通知正文 |
| clue.evidence_brief | 字符串数组 | `PushMessage.evidenceBrief` | 展开后的证据摘要 |
| escalated（可选） | true | 未建模（忽略） | 升级消息里带，仍按 L1 处理 |
| 客户端→中心 | `{"type":"ping","ts":...}` | `WsClient.startHeartbeat()` | 每 30 秒，中心循环只读消息不解析 |

### 10.3 签收 `POST /v1/push/{push_id}/ack`（AckApi.kt / AckReceiver.kt）

| 接口字段 | 方向 | 类型/示例 | Android 端对应 | 说明 |
|---|---|---|---|---|
| push_id | 路径 | `P-000123` | 通知 PendingIntent 里的 `AckReceiver.EXTRA_PUSH_ID` | 由通知按钮携带 |
| staff_id | 请求 | `duty_01` | `ConfigStore.staffId` | 缺失时通知按钮会提示先注册 |
| action | 请求 | `accept` / `dismiss` | `AckApi.ACTION_ACCEPT` / `ACTION_DISMISS` | 通知两个按钮 |
| note | 请求 | 空 | `AckApi.ack(note = "")` | 预留备注字段 |
| 响应 | — | 统一 `{ok,data,error}` | 成功则撤通知；失败弹「签收未送达中心」 | 404=推送不存在，400=人员未登记 |

### 10.4 历史补拉 `GET /v1/push/pending?staff_id=`（App 已不再调用，仅中心保留接口）

| 接口字段 | 类型 | Android 端对应 | 说明 |
|---|---|---|---|
| data.items[] | 数组 | —（App 不再拉取） | 空数组表示没有未签收 |
| items[].push_id / level / status / created_at | — | —（App 不再拉取） | status 只取 pending/escalated |
| items[].payload | JSON（被序列化成字符串也可能是对象） | `PushMessage.fromJson` 仍兼容解析 | 与 WS 消息同构 |
| items[].payload.clue.* | 同上表 | 同 PushMessage | 仅联调 curl 用 |

> 按本轮需求「不推送历史、有消息才推」，App 不再调用该接口：连接成功后只更新状态，
> 不补拉、不补弹；`AckApi` 里对应的 `fetchPending()` 已删除。

### 10.5 统计 `GET /v1/push/stats`（联调核对用）

| 字段 | 含义 |
|---|---|
| total / pending / acked / escalated / expired | 推送总数与各状态计数 |
| by_target | 按角色/staff 的分布，如 `by_target.duty_officer.acked` |
| by_level | 按级别分布，如 `by_level.L1.pending` |
| connections | 当前 WS 在线连接数（手机连上后应 +1） |
| enabled | 推送总开关（`config.yaml` 的 `push.enabled`） |

### 10.6 人员登记 `POST /v1/staff`（仅中心侧脚本/运维使用；App 已移除该功能）

> 单身份演示版删除了 App 内人员登记区域与 `StaffApi.kt`。固定身份 900003 由中心 seed 脚本写入，
> App 不再调用 `POST /v1/staff`；下表仅保留字段说明供中心侧排障参考。

| 字段 | 示例 | 说明 |
|---|---|---|
| staff_id | `duty_01` | 与 App 填的「人员 ID」一致 |
| name | `张值班` | 中心侧展示 |
| role | `duty_officer` | 5 个枚举之一，决定收哪些推送 |
| phone | 可空 | 预留 |
| on_duty | true | false 时不推送 |

### 10.7 本地存储（ConfigStore，SharedPreferences `wscf_push_config`）

| 键 | 含义 | 写入时机 |
|---|---|---|
| server_url | 中心地址（已规范化） | 默认值，首次启动即可用 |
| device_token | 设备令牌 token（WS 连接/签收凭证，永不过期） | 注册成功 / 收到 4401 或自动重注册前清除 |
| staff_id | 人员 ID（固定 900003） | `adoptDemoIdentity()` 写入 |
| server_device_id | 中心设备 ID | 注册成功 |
| client_id | 本机随机标识（卸载重装会变） | 首次读取自动生成 |

> 已移除登录相关的 `auth_token` / `police_id` / `user_name` / `user_role` 与 `wscf_push_ui` 里的 `role` 键：
> App 不再保存 JWT，也不再需要角色下拉框。

---

## 11. 源码结构（10 个 Kotlin 文件 + 资源）

```
app/src/main/java/com/wscf/push/
├── MainActivity.kt        # 唯一页面/启动页：固定身份、自动注册、通知权限、自动拉起服务、排障重注册
├── PushDetailActivity.kt  # 推送详情页：解析 push_payload、展示字段、签收/忽略
├── PushService.kt         # 前台服务：启动 WS、只处理 L1（通知+播报）、重连状态、4401 自动重注册、30s 心跳
├── WsClient.kt            # OkHttp WebSocket 封装：退避重连、心跳、4401 处理
├── ApiClient.kt           # 共享 OkHttpClient + X-Service-Token 拦截器 + 主线程回调 + 统一错误包装
├── RegisterApi.kt         # POST /v1/devices/register（固定身份 900003）
├── AckApi.kt              # POST /v1/push/{id}/ack（服务令牌旁路，无 JWT）；不再拉 /v1/push/pending
├── AckReceiver.kt         # 通知栏「签收/忽略」广播接收器（不打开 App）
├── NotificationHelper.kt  # 通知渠道、L1 通知构建（L2/L3 不弹）、通知点击打开详情页
├── PushMessage.kt         # 推送消息模型、JSON 解析与 toJson（兼容 payload 包装）
├── PushState.kt           # 进程内连接状态（服务写、界面读）
└── ConfigStore.kt         # 本地配置（SharedPreferences）+ 固定演示身份常量 + adoptDemoIdentity()
```

> 已删除 `LoginActivity.kt`、`LoginApi.kt`、`StaffApi.kt`、`res/layout/activity_login.xml` 及登录/人员登记相关 strings。
> 启动入口在 `AndroidManifest.xml` 里是 `.MainActivity`（MAIN/LAUNCHER，exported=true）；`PushDetailActivity` 为 `exported=false`、`parentActivityName=MainActivity`。
> 改动只涉及 `apps/android/` 下的文件，`build.gradle.kts` 未新增任何依赖（TextToSpeech 是系统 API）。

数据流：

```
MainActivity --注册--> RegisterApi --> 中心 /v1/devices/register
     |  (token 存 ConfigStore)
     +--ACTION_START--> PushService --WsClient--> 中心 /v1/push/stream
                                |                       |
                                |<---- clue.push -------+
                                +--> NotificationHelper --> 通知栏
                                           |  点「签收」
                                           v
                                      AckReceiver --> AckApi --> 中心 ack
                                +--> PushState.update() --> MainActivity 状态栏
                                +--> 连接成功只更新状态（不补拉历史，有消息才推）
```

---

## 12. 已知限制与待确认项

| 项 | 现状 | 建议 |
|---|---|---|
| 角色字段 | 注册接口没有 role，App 角色仅本机记录 | 若要 App 侧指定角色，需中心扩展 /v1/devices/register 或分两步（先 /v1/staff） |
| token 存储 | 普通 SharedPreferences（演示阶段） | 生产换 EncryptedSharedPreferences / Keystore |
| 开机自启 | 未实现 BOOT_COMPLETED | 现场要求「重启即恢复」时补一个轻量接收器 |
| 应用内消息列表 | 未实现（通知+签收为主；按需求也不拉历史） | 需要历史列表时加 Room，并接 /v1/push/pending 分页 |
| 补拉/补偿 | 按需求不做（未用 WorkManager） | 若将来要求断线补发，可加 work-runtime-ktx 周期任务 |
| 扫码配对 | 未实现（手输地址+ID） | 设计里提到扫码，需中心出二维码接口 |
| 通知渠道参数 | 渠道创建后由系统持久化，改代码对已装设备无效 | 调试时卸载重装，或改渠道 id |
| 多角色/多账号 | 一台手机一个 staff_id | 需要一机多岗时改造 ConfigStore 存列表 |
| 构建签名 | debug 签名，release 未配 | 交付时配 signingConfigs |
| 明文 HTTP | 演示允许 | 生产上 TLS，并把 cleartextTrafficPermitted 改 false |
| 应用名称 | `strings.xml` 的 `app_name`、`NotificationHelper.kt` 常驻通知标题、README 已全部统一为「警务通指挥中心」 | 无残留旧名；改后需重新构建安装才生效 |
## 单身份流程（2026-11-30，覆盖旧登录流程）

```text
启动 → MainActivity（唯一页面，无登录）
         ├─ ConfigStore.adoptDemoIdentity()
         │     staffId != 900003 / 无 token / 无本版身份标记（老版本 900001 的旧 token）→ 清 token/device_id，固定 900003
         ├─ 显示身份卡（演示值班员 · 值班民警 · 警号 900003 · 在岗）
         ├─ Android 13+ 申请 POST_NOTIFICATIONS
         ├─ 需要重注册 → POST /v1/devices/register（X-Service-Token，body staff_id=900003）
         └─ 注册成功 → startForegroundService(PushService) → WS /v1/push/stream?token=
```

**接口鉴权**：

| 接口 | 鉴权方式 | 说明 |
|---|---|---|
| `POST /v1/devices/register` | `X-Service-Token: wscf-service-local` | 中心无登录态时按 body 里的 staff_id 绑定设备（900003） |
| `GET /v1/push/pending?staff_id=` | 同上 | 中心保留接口，App **不再调用**（不补拉历史） |
| `POST /v1/push/{push_id}/ack` | 同上 | 签收 / 忽略 |
| `GET /v1/push/stream?token=` | device token（永不过期） | WS 长连接，只校验 devices.token，不需要 JWT |

WS 返回关闭码 **4401**（或 HTTP 401）时，`PushService` 不再直接退出：清 token 后用固定身份自动重新注册并重连，
**最多 3 次**（退避 3s/6s/9s），仍失败才发通知提示人工排查。

### 编译说明

开发机当前**没有 JDK / Android SDK**；请在 Android Studio 打开 `apps/android` 构建，或在中心机上执行
`bash scripts/build_android.sh`（产物 `dist/jingwutong-zhihuizhongxin-debug.apk`）：

```bash
cd apps/android
./gradlew assembleDebug   # 需要 ANDROID_HOME 指向 SDK
```
