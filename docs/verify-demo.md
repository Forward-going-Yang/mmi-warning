# 演示端到端验收（8501 后台 / 8502 大屏）

状态：可用 | 更新：2026-12-08 | 脚本：[scripts/verify_demo.py](../scripts/verify_demo.py)

相关：[redesign-8501-8502.md](redesign-8501-8502.md) · [portal-api.md](portal-api.md) · [demo-flow.md](demo-flow.md) · [health-check.md](health-check.md)

## 1. 一句话

一条命令、无浏览器，验收 8501 后台 / 8502 大屏的 **20 项常规检查**（页面、公开只读接口、root 登录与黑话词表、900002 脱敏、SSE 变更流），另含 1 项仅在 SSE 降级时执行的轮询兜底检查，
输出对齐的结果表格，退出码 0（通过）/ 1（失败）。

## 2. 适用场景与边界

适用：

- 演示前自检：确认 .156 的 8501/8502、数据库、鉴权、大屏数据链路都是通的；
- 部署/重启后回归（如 2026-12-08 `.142` 判级重启后）；
- 问题定位：失败项直接指向具体接口与断言，不用翻浏览器控制台。

不做（刻意保持简单、可重复）：

- **只读**：除 `POST /api/auth/login`（只签发 JWT，不改业务数据）外全部是 GET；不写库、不删测试数据、不触发复核/已读、不调用模型推理；
- **不需要浏览器**：纯 HTTP（Python 标准库），可在开发机、`.156`、CI 任意位置运行；
- 不替代人工走查：点击、音频回听、视觉动效仍按 [manual-walkthrough.md](manual-walkthrough.md) 执行。

## 3. 前置条件

| 项 | 要求 |
|---|---|
| 网络 | 能访问 `http://192.168.1.156:8501` 与 `:8502`（或开发机网关 `8511` / `8512`，用参数覆盖） |
| 账号 | 演示账号 `900001/123456`（root）、`900002/123456`（leader）；账号在 PG `core.users`（`WSCF_PORTAL_ACCOUNT_SOURCE=auto/postgres`），或 `WSCF_PORTAL_DEV=1` 时回退演示账号 |
| 数据库 | Portal `/api/health` 返回 `db=true`（PostgreSQL 在 `.156`） |
| SSE | portal 的 `WSCF_CENTER_API` 指向中心 `.142:8080`，且中心 `/v1/stream` 在推送（`2026-12-08` 判级已重启） |
| Python | 3.8+，仅标准库（`urllib` / `http.client`），无需 `pip install` |

## 4. 用法

```bash
# 默认：.156 上的生产演示环境
python3 scripts/verify_demo.py

# 指定地址（开发机网关 / 预发环境）
python3 scripts/verify_demo.py \
    --admin http://127.0.0.1:8511 \
    --screen http://127.0.0.1:8512

# 输出 JSON 报告 + 明细，便于留档
python3 scripts/verify_demo.py --json-out /tmp/wscf-verify.json -v
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `--admin` | `http://192.168.1.156:8501` | 后台 8501 基地址 |
| `--screen` | `http://192.168.1.156:8502` | 大屏 8502 基地址 |
| `--timeout` | `5.0` | 单次 HTTP 超时（秒） |
| `--sse-timeout` | `10.0` | SSE 等待首个事件的最长时间（秒）；健康时收到首事件即返回 |
| `--retries` | `1` | 传输错误 / 502-504 的重试次数（只读请求，安全） |
| `--strict-sse` | 关 | SSE 降级 WARN 也按失败处理（退出码 1） |
| `--json-out` | 空 | 把完整结果写入 JSON 文件 |
| `--no-color` | 关 | 禁用 ANSI 颜色（重定向到日志时自动无色） |
| `-v, --verbose` | 关 | 额外打印每项检查的开始/结果与总耗时 |

环境变量（优先级低于命令行参数）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `WSCF_VERIFY_ADMIN` | `http://192.168.1.156:8501` | 同 `--admin` |
| `WSCF_VERIFY_SCREEN` | `http://192.168.1.156:8502` | 同 `--screen` |
| `WSCF_VERIFY_ROOT_ID` | `900001` | root 警号 |
| `WSCF_VERIFY_LEADER_ID` | `900002` | 非 root（leader）警号 |
| `WSCF_VERIFY_PASSWORD` | `123456` | 演示密码 |

## 5. 检查项矩阵

编号与脚本输出一致：**#1~#20 为 20 项常规检查**；#21 仅在 #20（SSE）降级时实际执行，SSE 正常时输出 SKIP。

| # | 检查项 | 请求 | 断言 / 说明 |
|---|---|---|---|
| 1 | 8501 页面 | `GET /`（8501） | HTTP 200、`Content-Type: text/html`、含 `<html>`/`</html>`/`id="root"`（SPA 挂载点） |
| 2 | 8502 页面 | `GET /`（8502） | 同上（大屏 SPA） |
| 3 | 8501 健康 | `GET /api/health` | 200、`ok=true`、`db=true`（PostgreSQL 可用）、记录 `version` |
| 4 | 8502 健康 | `GET /api/health` | 同上（大屏进程与依赖） |
| 5 | 8501 树 | `GET /api/tree` | 200、数组、≥1 监区、每监区有 `cells[]`、每监室有 `cell_id`/`inmates[]`、监室数 > 0 |
| 6 | 8502 树 | `GET /api/tree` | 同上（大屏左栏数据源） |
| 7 | 监室 | `GET /api/cells` | 200、`{items,total}`、非空、首项含 `cell_id/area_id/name/inmate_count` |
| 8 | 线索 | `GET /api/clues` | 200、`{items,total}`、首项含 `clue_id/level/risk_label/inmate_name`；为空则 related 检查 SKIP |
| 9 | 8501 状态快照 | `GET /api/screen/state` | 200、含 `inmates/messages/verdicts/stats/clues`、`stats` 含 `l1/l2/l3/total`、有 `ETag` 头 |
| 10 | 8502 状态快照 | `GET /api/screen/state` | 同上（大屏主数据源） |
| 11 | ETag/304 | 带 `If-None-Match` 再取 state | 命中 `304` 为 PASS；因实时库可能写入而返回 200 记 WARN（不判失败） |
| 12 | 线索解释 | `GET /api/clues/{id}/related`（8501） | 200、含 `clue/factors/messages/context_refs`、`clue.clue_id` 一致 |
| 13 | 线索解释 | 同上（8502） | 同上（大屏右栏/底部解释面板数据源） |
| 14 | root 登录 | `POST /api/auth/login` 900001/123456 | 200、`token` 非空、`user.role=root`、`police_id` 一致 |
| 15 | 当前账号 | `GET /api/auth/me`（root token） | 200、`role=root`、`police_id` 一致（验证 Bearer 生效） |
| 16 | 黑话词表 | `GET /api/rules/slang`（root token） | 200、无 token 应 401；含 `path/terms/festivals`、`terms` 非空且每项有 `term` |
| 17 | 狱警全量对照 | `GET /api/staff`（root token） | 200、非空、每项 `masked=false`、`police_no` 不含 `*`（保存 root 样本供 #19 对比） |
| 18 | leader 登录 | `POST /api/auth/login` 900002/123456 | 200、token 非空、`user.role=leader` |
| 19 | 非 root 脱敏 | `GET /api/staff`（900002 token） | 200、非空、每项 `masked=true`；`name`/`police_no` 含 `*`；与 root 原值不同（逐人对比） |
| 20 | SSE 变更流 | `GET /api/screen/stream`（8502，`Accept: text/event-stream`） | 200 且 `Content-Type: text/event-stream`；收到 `system.status` 或 `screen.changed`；失败/超时/`screen.error` 记 WARN 并打印降级提示 |
| 21 | 降级轮询 | #20 非 PASS 时：`GET /api/screen/state` ×2（间隔 0.4s） | 两次均 200 且含 `stats` 为 PASS（证明降级可用）；#20 PASS 时 SKIP |

> 编号 20/21 的判定语义：SSE 只承担“变更通知”，数据始终走 `state`。SSE 不可用时大屏前端会自动按 1s 轮询，因此**默认判 WARN、不影响退出码**；
> 若验收要求“SSE 必须通”，加 `--strict-sse`。

## 6. 输出与退出码

真实输出示例（2026-12-08，见第 10 节）：

```text
========================================================================================================================
WSCF 演示端到端验收  2026-12-08 09:02:11
后台 8501：http://192.168.1.156:8501
大屏 8502：http://192.168.1.156:8502
------------------------------------------------------------------------------------------------------------------------
#    检查项                              结果     耗时  说明
------------------------------------------------------------------------------------------------------------------------
1    8501 页面 GET /                     PASS     27ms  HTTP 200, text/html, 0.9 KB
2    8502 页面 GET /                     PASS      8ms  HTTP 200, text/html, 0.4 KB
...
8    8501 /api/clues                     PASS     23ms  线索 total=474 本页=50，样本 C-000477（L1 无风险指向）
9    8501 /api/screen/state              PASS     39ms  8501 犯人=1 消息=60 线索=30 判断=30 stats={'l1': 5, ...}
...
19   GET /api/staff（900002 脱敏）       PASS      8ms  非 root 视角已脱敏：4 人 masked=true（与 root 对比 4 人）...
20   8502 SSE /api/screen/stream         PASS     15ms  event=screen.changed 已收到（15 ms，事件=screen.changed）...
21   8502 轮询降级 /api/screen/state     SKIP      0ms  SSE 正常，无需降级轮询
------------------------------------------------------------------------------------------------------------------------
汇总：PASS 20  WARN 0  SKIP 1  FAIL 0  用时约 0.4s
结论：全部通过，退出码 0
```

退出码：

| 码 | 含义 |
|---|---|
| `0` | 无 FAIL；SSE 降级 / ETag 未命中的 WARN 已给出提示，不影响退出码 |
| `1` | 存在 FAIL；或加 `--strict-sse` 且 #20（SSE）为 WARN（该开关只升级 SSE 项，不含 ETag 等其它 WARN） |
| `2` | 参数用法错误（如 `--timeout <= 0`） |

有 FAIL / 严格模式 WARN 时，表格下方会打印「失败/WARN 明细」；SSE 降级时额外打印「SSE 提示」，指向 `WSCF_CENTER_API` 与 `.142:8080 /v1/stream`。

`--json-out` 报告结构：

```json
{
  "generated_at": "2026-12-08T09:02:11+08:00",
  "targets": {"admin": "http://192.168.1.156:8501", "screen": "http://192.168.1.156:8502"},
  "strict_sse": false,
  "summary": {"PASS": 20, "FAIL": 0, "WARN": 0, "SKIP": 1},
  "sse_degraded": false,
  "sse_hint": "",
  "exit_code": 0,
  "checks": [
    {"name": "8501 页面 GET /", "status": "PASS", "detail": "HTTP 200, text/html, 0.9 KB", "elapsed_ms": 27.1}
  ]
}
```

## 7. SSE 说明（system.status / screen.changed）

- 大屏不直连中心：浏览器 → `8502 /api/screen/stream` → portal 代理中心 `WSCF_CENTER_API + /v1/stream`（默认 `http://192.168.1.142:8080`）。
- portal 把上游所有命名事件（`system.status`、`clue.created`、`alarm.triggered` …）**统一改写为 `screen.changed`**（见 [app/portal/api/screen.py](../app/portal/api/screen.py)）。
  因此脚本接受 **`system.status` 或 `screen.changed` 任一**；首个事件通常就是 `screen.changed`，其 `data` 为 `{"llm":true,"asr":true,"emotion":true,"vector":true,"edge":true}` 这类
  `system.status` 载荷（事件名被改写、数据未改），脚本会识别并注明。
- SSE 只是“变更通知”，不携带业务数据；数据仍由前端重新拉取 `GET /api/screen/state`（ETag/304）。脚本因此把 SSE 失败视为**可降级**：
  - 503 `E_CENTER_UNAVAILABLE`、连接拒绝、读超时、`screen.error`、非预期事件 → WARN + 降级提示；
  - 随后用两次 `state` 轮询验证降级路径可用（#21）；
  - 需要“SSE 必须通”时用 `--strict-sse` 把 WARN 升级为失败。
- `screen.error` 的 `data` 会带上游错误码/说明（如 `E_CENTER_STREAM`），脚本会打印出来便于定位。

## 8. 常见问题

| 现象 | 可能原因 / 处理 |
|---|---|
| #14/#18 `401 E_AUTH_REQUIRED` | 账号密码错，或 PG `core.users` 账号源不可用且未开 `WSCF_PORTAL_DEV`；确认 `config/portal.env` 与部署环境 |
| #3/#4 `db=false` | PostgreSQL 不可用；看 `.156` 的 PG 状态与 `WSCF_PORTAL_DSN` |
| #20 WARN `HTTP 503 E_CENTER_UNAVAILABLE` | portal 未配置 `WSCF_CENTER_API`，或中心不可达；先 `curl -N http://192.168.1.142:8080/v1/stream` 验证 |
| #20 WARN 读超时（连接已建立但无推送） | 中心在跑但 `/v1/stream` 不推事件（刚重启/无变更）；大屏轮询兜底，功能不受影响 |
| #9/#10 `clues 既不是数组也不是 {items,total}` | 接口契约变更；核对 `build_screen_state` 与本文矩阵 |
| #12/#13 `404 E_NOT_FOUND` | 线索被删/为空；重跑取新 `clue_id`，或确认 `/api/clues` 有数据 |
| 页面 200 但接口失败 | portal 进程在、DB/中心异常；先看 `/api/health` 与 `journalctl -u wscf-portal-admin` |
| 跨网段访问慢/超时 | 加大 `--timeout`，或在 `.156` 上直接运行；也可用开发机网关 8511/8512 |

## 9. 与 `scripts/health_check.sh` 的关系

| | `scripts/health_check.sh` | `scripts/verify_demo.py` |
|---|---|---|
| 定位 | 部署/巡检 | 演示端到端验收 |
| 范围 | systemd 单元、PG、模型状态、边缘、GPU、日志 | 仅 HTTP：页面 + 契约接口 + 鉴权/脱敏 + SSE |
| 依赖 | ssh / systemctl / nvidia-smi / psql 等 | Python 标准库 + 网络可达 |
| 输出 | 巡检报告 | 结果表格 + JSON + 退出码 |

两者互补：先用 `health_check.sh` 确认机器与服务在，再用本脚本确认“演示链路”真的可用。

## 10. 最近运行记录

- 时间：2026-12-08 09:02（Asia/Shanghai）
- 版本（记录时）：`master f54e7b5` / SVN `r166`；8501/8502 已上线；`.142` 判级已重启
- 命令：

  ```bash
  python3 scripts/verify_demo.py --no-color --json-out /tmp/verify-final.json
  ```

- 结果：**PASS 20 / WARN 0 / SKIP 1 / FAIL 0，退出码 0，用时约 0.4s**
  - 关键值：`/api/health` `ok=true db=true version=0.1.0`；tree 监区 3 / 监室 1 / 犯人 1；clues `total=474`，样本 `C-000477`；
  - related `factors=3`、相关消息 2；slang 词条 4、节日 3；
  - staff：root 4 人 `masked=false`（王五 / 900101 / 13800000101），leader 4 人 `masked=true`（王* / 900*** / 138****0101）；
  - SSE：15ms 收到 `screen.changed`，data 为 system.status flags。
- 降级演练（临时 stub，仅测试脚本逻辑，不触碰生产）：
  - SSE 返回 503 → WARN + `SSE 提示` + 轮询降级 PASS，退出码 0；
  - SSE 挂起 1s（`--sse-timeout 1`）→ WARN + 提示，退出码 0；
  - 加 `--strict-sse`（仅 SSE 项 WARN 时）→ 退出码 1；
  - 目标不可达（`http://127.0.0.1:9`）→ 多项 FAIL，退出码 1。

## 11. 维护约定

1. 新增/修改 8501/8502 契约接口时，在 `scripts/verify_demo.py` 增加对应 `check_*`，并同步本文件第 5 节矩阵；
2. 保持**只读**：新增检查优先 GET；确需写接口时单独开关并默认关闭，且不得删除/污染演示数据；
3. SSE 事件名变更时同步脚本常量 `SSE_EVENTS` 与本文件第 7 节；
4. 演示前固定跑一遍，把 `--json-out` 结果与第 10 节记录一起留档。
